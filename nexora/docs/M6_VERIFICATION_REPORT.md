# Phase 17 M6 — Final Verification & Release Sign-Off Report

**Updated (UTC):** `2026-12-24T08:51Z`  
**Target release gate:** `READY FOR STAGING`  
**Overall M6 verdict:** **`NOT READY`**  
**Can Phase 17 be officially closed?** **No** — `H3` pinning and all locally executable checks passed, but required backend Python `3.12`, Docker/`L5`/`nginx -t`, Compose 2-replica, and local `pgvector` checks remain **`BLOCKED`** due to unavailable runtimes/infrastructure in this container. *(Staging-only Neon, Clerk, R2, and Gemini checks also remain **`BLOCKED`**.)*

> [!IMPORTANT]
> Only `PASS`, `FAIL`, `BLOCKED`, and `NOT APPLICABLE` are used below. Skipped integration tests and unexecuted checks are **always** marked **`BLOCKED`**, never `PASS`. No secrets are printed anywhere in this report or repository files.

---

## 1. Final `H3` Digest & GitHub Actions SHA Pinning Evidence

All values were resolved live from `registry-1.docker.io` and `api.github.com` at `2026-12-24T08:42:38Z` and applied to repository files during this pass. Zero placeholder markers (`VERIFY-DIGEST-BEFORE-MERGE` / `VERIFY-SHA-BEFORE-MERGE`) remain outside negative assertions in `backend/tests/test_phase17_m5_packaging.py`.

### 1A. Docker Base-Image Manifest Digests (`7` pinned lines across `5` unique images)

| Source Tag | Top-Level OCI Index Digest | Supported Platforms | Applied In |
|---|---|---|---|
| `python:3.12-slim` | `sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76` | `linux/amd64`, `linux/arm/v5`, `linux/arm/v7`, `linux/arm64/v8`, `linux/386`, `linux/ppc64le`, `linux/riscv64`, `linux/s390x` | `backend/Dockerfile` (`builder`, `runtime`) |
| `oven/bun:1.4.5-alpine` | `sha256:da816670775f4c2b4e990b6b1847cf5540dcdc721a42033dd331ce7a88ba6a3b` | `linux/amd64`, `linux/arm64` | `Dockerfile.frontend` (`bun_bin`) |
| `node:22-alpine` | `sha256:83d923b3c7447fd998cbada9d918d67f64efc7375a104f4ce681f0e8cd496400` | `linux/amd64`, `linux/arm/v6`, `linux/arm/v7`, `linux/arm64/v8`, `linux/s390x` | `Dockerfile.frontend` (`builder`) |
| `nginxinc/nginx-unprivileged:1.27-alpine` | `sha256:65e3e85dbaed8ba248841d9d58a899b6197106c23cb0ff1a132b7bfe0547e4c0` | `linux/amd64`, `linux/arm/v6`, `linux/arm/v7`, `linux/arm64`, `linux/386`, `linux/ppc64le`, `linux/riscv64`, `linux/s390x` | `Dockerfile.frontend` (`runtime`), `docker-compose.yml` (`reverse-proxy`) |
| `pgvector/pgvector:pg16` | `sha256:e6d8e5e37ceb25639628e11ca011b90ff6f2b7beb9c2698b2575f3b0038a4c30` | `linux/amd64`, `linux/arm64` | `docker-compose.yml` (`local-db`) |

*Verified metadata:* `nginxinc/nginx-unprivileged:1.27-alpine` (`linux/amd64` config blob) declares `NGINX_VERSION=1.27.5` (`org.opencontainers.image.version=1.27.5-alpine`, revision `d5fb0119cf5c6a94cba03474ccc841bbe037fa87`), meeting `>= 1.27.3` for upstream `zone` + `server ... resolve`.

### 1B. GitHub Actions Commit SHAs (`11` pinned `uses:` lines across `6` unique Actions)

| Action | Verified 40-Char Commit SHA | Semver Comment | Applied In |
|---|---|---|---|
| `actions/checkout` | `11d5960a326750d5838078e36cf38b85af677262` | `# v4.4.0` | `.github/workflows/backend-ci.yml` (2×), `.github/workflows/frontend-ci.yml` (2×) |
| `actions/setup-python` | `a26af69be951a213d495a4c3e4e4022e16d87065` | `# v5.6.0` | `.github/workflows/backend-ci.yml` (1×) |
| `actions/setup-node` | `49933ea5288caeca8642d1e84afbd3f7d6820020` | `# v4.4.0` | `.github/workflows/frontend-ci.yml` (1×) |
| `oven-sh/setup-bun` | `0c5077e51419868618aeaa5fe8019c62421857d6` | `# v2.2.0` | `.github/workflows/frontend-ci.yml` (1×) |
| `docker/setup-buildx-action` | `8d2750c68a42422c14e847fe6c8ac0403b4cbd6f` | `# v3.12.0` | `.github/workflows/backend-ci.yml` (1×), `.github/workflows/frontend-ci.yml` (1×) |
| `docker/build-push-action` | `10e90e3645eae34f1e60eeb005ba3a3d33f178e8` | `# v6.19.2` | `.github/workflows/backend-ci.yml` (1×), `.github/workflows/frontend-ci.yml` (1×) |

---

## 2. Modified Files (This Execution Pass)

1. `backend/Dockerfile` — pinned both `FROM python:3.12-slim` stages; removed placeholder header.
2. `Dockerfile.frontend` — pinned `oven/bun:1.4.5-alpine`, `node:22-alpine`, and `nginxinc/nginx-unprivileged:1.27-alpine`; removed placeholder header.
3. `docker-compose.yml` — pinned `nginxinc/nginx-unprivileged:1.27-alpine` and `pgvector/pgvector:pg16`; removed placeholder header.
4. `.github/workflows/backend-ci.yml` — pinned all 5 `uses:` lines to 40-char SHAs + exact `# vX.Y.Z` comments; removed placeholder header.
5. `.github/workflows/frontend-ci.yml` — pinned all 6 `uses:` lines to 40-char SHAs + exact `# vX.Y.Z` comments; removed placeholder header.
6. `backend/tests/test_phase17_m5_packaging.py` — updated 3 obsolete placeholder assertions (`"VERIFY-DIGEST-BEFORE-MERGE" in compose`, `"VERIFY-SHA-BEFORE-MERGE" in backend_ci`, `"VERIFY-SHA-BEFORE-MERGE" in frontend_ci`) to strictly enforce **absence** of placeholder markers and **exact** pinned `@sha256` digests / 40-char SHAs.
7. `docs/DEPLOYMENT_RUNBOOK.md` — marked the 4 `H3` pinning items `[x]` with verification timestamp; left the Compose 2-replica smoke test unchecked `[ ]`.

**Unchanged boundaries (verified via `sha256sum` & static checks):**
- `package.json`: `bef72fb61aa915301f5eae6e1b2c65be9d83f869c079b298d9b5ad2f06290389` (unchanged)
- `bun.lock`: `b243eac82f45d35da361c0ebcd285410fabe2038aca5f03751fee25abbb8db71` (unchanged)
- `backend/requirements.txt`: `5f3e3fdabbf45ca17e6506950ebcba6247d6c4c84a3d2839c8db89a52bdca7d5` (unchanged)
- `package-lock.json`: absent
- Migrations: `20261218_0001`–`20261222_0006` (6 files, linear chain, **no migration `0007`**)
- `rag_min_similarity_score`: `0.35` (`backend/app/core/config.py:182`)
- HTTP routes in `backend/app/main.py`: only `@app.get("/", include_in_schema=False)`

---

## 3. Defects Found & Fixed in This Pass

- **Defect caught before CI failure — Obsolete placeholder assertions in `backend/tests/test_phase17_m5_packaging.py`:** Applying `H3` pins would have broken `test_compose_network_isolation_and_shutdown_budget()` and `test_dockerfiles_ci_workflows_and_runbooks_follow_m5_security_rules()` because lines 388, 499, and 508 asserted `"VERIFY-DIGEST-BEFORE-MERGE" in compose` and `"VERIFY-SHA-BEFORE-MERGE" in backend_ci/frontend_ci`.
  - **Fix:** Replaced those assertions with strict checks verifying placeholders are **removed** and every Dockerfile, Compose, and workflow ref matches the exact verified digest / 40-char SHA regex (`^\s+uses:\s+[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}\s+#\s+v\d+\.\d+\.\d+$`).
  - **Verification:** Passed standalone Python 3.11 stdlib execution of those assertions plus `ast.parse()`, line-length `<= 100`, and EOF checks. *(Full `pytest` execution remains **`BLOCKED`** until run on Python 3.12 runner.)*

---

## 4. Verification Results Matrix

### 4A. Executed Commands & Results

| Check | Exact Command | Result | Evidence / Counts |
|---|---|---|---|
| **Frontend frozen install** | `bun install --frozen-lockfile` | **`PASS`** | `bun v1.4.5`: `Checked 270 installs across 379 packages (no changes) [51.00ms]`, exit `0`; SHA-256 unchanged |
| **Frontend lint** | `bun run lint` (`tsc --noEmit`) | **`PASS`** | Exit `0`, zero TypeScript errors |
| **Frontend unit tests** | `bun run test` (`vitest run`) | **`PASS`** | `2` test files (`helpers.test.ts` 7, `components.test.tsx` 2); **`9 passed, 0 failed, 0 skipped, 0 errors`** (`3.17s`), exit `0` |
| **Frontend production build** | `bun run build` (`vite build`) | **`PASS`** | `vite v8.4.4`: built `dist/` in `831ms` (`index.html 1.35 kB`, `index-BIoF89LV.css 39.43 kB`, `index-CgVTvpNh.js 902.47 kB`), exit `0` *(non-fatal warnings: `__dirname` in `vite.config.ts:22:40`, JS chunk `> 500 kB`)* |
| **Frontend security audit** | `bun audit --audit-level=high` | **`PASS`** | `No vulnerabilities found (checked 342 packages) [207.00ms]`, exit `0` |
| **`H3` pin integrity & placeholder removal** | Python stdlib regex + grep across Dockerfiles, Compose, workflows | **`PASS`** | `7/7` image refs match verified OCI index digests; `11/11` CI `uses:` lines match verified 40-char SHAs + `# vX.Y.Z`; `0` leftover placeholders outside negative test assertions; no tabs; single trailing newline |
| **Strict repo boundaries & Python AST** | `ast.parse` on 134 `.py` files + boundary assertions | **`PASS`** | `134` files parsed (`0` syntax errors); `test_phase17_m5_packaging.py` lines `<= 100`; `6` migrations (`0001`–`0006`); `rag_min_similarity_score=0.35`; only `GET /` in `main.py` |
| **Updated M5 `H3` assertions (stdlib mirror)** | Standalone Python execution of new digest/SHA assertions | **`PASS`** | All updated `H3` checks passed *(does **not** substitute for `pytest`)* |

### 4B. Remaining `BLOCKED` Checks *(Exact Prerequisites, Commands, Expected Results & Required Evidence)*

| Check | Result | Why Blocked Here | External Runner Requirements & Commands |
|---|---|---|---|
| **Backend Ruff lint & format** | **`BLOCKED`** | `python3.12`, `pip`, `ruff` missing | **Runner:** Python `3.12` venv (`backend/requirements.txt`). `cd backend && ruff check . && ruff format --check .` → **Expect:** exit `0`, zero lint/format diffs. **Evidence:** full output. |
| **Alembic single head (`20261222_0006`)** | **`BLOCKED`** | `alembic` missing | **Runner:** Python `3.12` venv. `python -c "import sys; from alembic.config import Config; from alembic.script import ScriptDirectory; h=ScriptDirectory.from_config(Config('alembic.ini')).get_heads(); print(h); sys.exit(0 if h==['20261222_0006'] else 1)"` + `alembic current` against migrated DB. **Evidence:** stdout showing single head `['20261222_0006']`. |
| **Full backend `pytest` (M1–M5 regressions)** | **`BLOCKED`** | `pytest` & backend deps missing | **Runner:** Python `3.12` venv. `cd backend && pytest -rs` + targeted M2/M3/M4/M5 suite (`-v -rs`). **Expect:** `0` failed/errors; report exact `passed`/`skipped`/`failed`/`errors`. Any skipped test = **`BLOCKED`**. |
| **Backend `pip-audit --strict`** | **`BLOCKED`** | `pip-audit` missing | **Runner:** Python `3.12` venv with CI-only `pip-audit`. `pip-audit -r requirements.txt --strict`. **Expect:** zero unignored advisories. **Evidence:** full audit table. |
| **CI workflow YAML schema & `imagetools` re-check** | **`BLOCKED`** | `PyYAML`, `actionlint`, `docker` missing | **Runner:** CI runner / Docker Buildx host. Validate YAML syntax (or `actionlint`) and confirm `docker buildx imagetools inspect` matches Section 1A digests. **Evidence:** `buildx version`, raw inspect outputs, workflow run URL/log. |
| **Docker builds & `L5` compatibility** | **`BLOCKED`** | `docker` daemon unavailable | **Runner:** Docker Buildx. `docker build -f backend/Dockerfile -t nexora-backend:m6 ./backend` and `docker build -f Dockerfile.frontend --build-arg VITE_API_BASE_URL=/api/v1 -t nexora-frontend:m6 .`. **Expect:** Bun binary runs on `node:22-alpine`; wheels (`pymupdf`, `psycopg[binary]`, `pgvector`) install cleanly on `python:3.12-slim`. **Evidence:** build logs + `docker history --no-trunc`. |
| **Nginx `>= 1.27.3` & `nginx -t`** | **`BLOCKED`** | Host `nginx` is `1.22.1`; `docker` absent | **Runner:** Docker. Run `nginx -v` and `nginx -t` inside `nexora-frontend:m6` against both `deploy/nginx/frontend.conf` and `deploy/nginx/reverse-proxy.conf`. **Expect:** `1.27.5` (`>= 1.27.3`), both `syntax is ok`. **Evidence:** raw stdout. |
| **Non-root UIDs & image healthchecks** | **`BLOCKED`** | `docker` absent | **Runner:** Docker. `docker run --rm --entrypoint id nexora-backend:m6` (`10001:10001`), `nexora-frontend:m6` (`101`); confirm `healthy` in `docker compose ps`. |
| **Compose 2-replica config, `H1`, `H2`, failover & shutdown** | **`BLOCKED`** | `docker` & `backend/.env` absent | **Runner:** Docker Compose `>= v2.24` with local-only `backend/.env`. Run `config --quiet`, `--profile local-db up -d local-db`, `alembic upgrade head`, `up --build -d`, probe `/healthz`, `/`, `/api/v1/health`, `/live`, `/ready` (single-replica, zero `503` retry), spoofed XFF, `restart backend-1`, `time docker compose stop backend-1` (`< 35s`). **Evidence:** `compose ps`, `curl -i`, replica access logs, shutdown logs. |
| **Local `pgvector` `EXPLAIN` (`psycopg3` `char(64)[]`)** | **`BLOCKED`** | `docker`, `psycopg`, `sqlalchemy`, `pgvector` absent | **Runner:** Migrated `local-db` (`20261222_0006`) + Python `3.12`. Seed 10k–50k rows; run parameterized SQLAlchemy/`psycopg3` `EXPLAIN (ANALYZE, BUFFERS)` for `rate_limiter_pg.py:472–489` with 1-key & 2-key `key_hmacs` + `force_generic_plan`/`force_custom_plan` + `global_count` & `active_keys` queries. **Evidence:** raw query plans & buffer/time stats. |
| **Live PG pytest (`test_live_postgres_multiconnection_...`)** | **`BLOCKED`** | `pytest`, `TEST_DATABASE_URL`, PG absent | **Runner:** Migrated `local-db`, then Neon. `TEST_DATABASE_URL=... pytest tests/test_phase17_m3_rate_limiting.py -k test_live_postgres_multiconnection_rate_limit_concurrency -v -rs`. *(Single-process 6-thread test; skipped = `BLOCKED`.)* |
| **Multi-replica concurrency, Tier A–D load, pruning, timeouts, fail-closed `503`, HMAC rotation & claim-release fencing** | **`BLOCKED`** | `docker` & PG absent | **Runner:** 2-replica Compose + `local-db` first, then Neon. Burst Tiers `A`/`B1`/`B2`/`C`/`D` across both replicas; verify pruning drain, advisory-lock timeout `503` (zero Nginx retry), DB disconnect `503` + recovery, dual-key HMAC overlap/cleanup, and fencing races (release vs delete `ON DELETE CASCADE`, vs `_finalize_indexed_fenced`, final-attempt rollback, stale-worker steal). **Evidence:** latency/lock metrics, `429`/`503` logs, fencing race logs. |
| **Staging Neon branch verification** | **`BLOCKED`** | `DATABASE_URL` / `DATABASE_URL_DIRECT` unset | **Runner:** Staging Neon branch (pooled + direct URLs). Verify `alembic current`/`upgrade head` via direct URL, connection-pool budget, and repeat local `pgvector` suite. **Evidence:** redacted logs & plans. |
| **`/api/v1/health/ready` contract (DB + config flags only)** | **`BLOCKED`** | Backend runtime & staging env absent | **Runner:** Staging deploy. Confirm `503` degraded vs `200` ready (live `SELECT 1` for DB + presence flags only for Clerk/R2/Gemini; **does not probe live external reachability**). |
| **Clerk live auth & production startup guardrails** | **`BLOCKED`** | `CLERK_*` & backend runtime absent | **Runner:** Staging. Verify invalid/HTTP/localhost/placeholder `APP_ENV=production` failures + real JWT (`200`) / invalid JWT (`401`) / optional Svix webhook. **Evidence:** redacted status summary. |
| **Cloudflare R2 live upload, checksum, retry & outbox CLI** | **`BLOCKED`** | `R2_*` & backend runtime absent | **Runner:** Staging bucket. Verify presigned upload/checksum/download/delete, transient retry/backoff, and `python -m app.cli.outbox inspect --limit 50 --json` (no raw `object_key`). **Evidence:** redacted CLI JSON & statuses. |
| **Gemini live embeddings & generation** | **`BLOCKED`** | Python `google-genai` backend runtime absent *(host `GEMINI_API_KEY` unused outside Python backend)* | **Runner:** Staging via Nexora backend. Verify `gemini-embedding-2` returns `1536`-d vector and `gemini-helium` / `gemini-4-neon` succeed (deprecated models rejected). **Evidence:** redacted dimension & model check output. |

---

## 5. Final Audit & Deferred Items Summary

- **Frontend (`bun audit --audit-level=high`):** `PASS` — `0` vulnerabilities across `342` packages.
- **Backend (`pip-audit -r requirements.txt --strict`):** `BLOCKED` (must run on Python `3.12` CI runner).
- **Deferred (non-M6):** `L8` (splitting dev dependencies out of `backend/requirements.txt`) remains deferred to a separately authorized future milestone.
- **`READY FOR PRODUCTION`:** Deferred until a separate post-staging sign-off pass with zero `BLOCKED` rows across Neon, Clerk, Cloudflare R2, and Gemini.

---

## 6. Final Release Decision

- **Verdict:** **`NOT READY`** (target gate: `READY FOR STAGING`).
- **Official Phase 17 Closure:** **Not yet.** `H3` pinning is now complete and locally verified (`0` placeholders left, `100%` of frontend & static checks `PASS`), leaving the external Python `3.12`, Docker/`L5`/`nginx -t`, Compose 2-replica, local `pgvector`, and staging integration runs above as the sole remaining gates.
- **Exact next operational action:** Run the external CI/Docker runner pass (`backend-ci.yml` + `frontend-ci.yml` + Docker Compose `--profile local-db` smoke stack + local `pgvector` checks), then supply the redacted command outputs so this matrix can be finalized for **`READY FOR STAGING`** before repeating against staging Neon, Clerk, R2, and Gemini.

> **Audit Addendum (2026-12-24):** The historical M6 records above are preserved unchanged. On extraction of `nexora_final_zip.zip` (baseline commit `40b0731dc12223091f3452f2061e3f70365e580f`), `backend/Dockerfile` was absent (`5/7` image refs on disk). Subsequent remediation and verification results are tracked in `NEXORA_EXECUTION_LOG.md`, `NEXORA_FINAL_VERIFICATION_REPORT.md`, and `NEXORA_REMAINING_BLOCKERS.md`.
