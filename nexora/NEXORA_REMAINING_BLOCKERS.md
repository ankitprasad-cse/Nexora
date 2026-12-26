# NEXORA — Remaining Blockers

Updated after Final Blocker Remediation execution (target release gate: **`READY FOR STAGING`** — NOT production sign-off).

**Current Status:** All local security/audit failures, dependency splits, container builds, Nginx validations, and live 2-replica Docker Compose smoke tests now **`PASS`** (with the approved `<= 30`-day `pillow==13.0.0` exception). Only **external staging service verification** (and remote GitHub Actions CI) remain **`BLOCKED`**.

---

## 1. Security / Dependency Audit — `PASS` (with Approved `<= 30d` Exception)
- `pip-audit -r backend/requirements.txt --strict --ignore-vuln CVE-2026-137940` → **`No known vulnerabilities found, 1 ignored` (exit `0`)**
- `pip-audit -r backend/requirements-dev.txt --strict --ignore-vuln CVE-2026-137940` → **`No known vulnerabilities found, 1 ignored` (exit `0`)**
- `clerk-backend-api` upgraded `1.8.0` → **`7.3.0`**, unlocking `cryptography` `43.0.3` → **`50.0.2`** (clears all `6` unique `cryptography` advisories: `PYSEC-2026-1284`, `PYSEC-2026-2141`, `PYSEC-2026-35`, `GHSA-537c-gmf6-5ccf`, `PYSEC-2026-3553`, `PYSEC-2026-3554`).
- `L8` split completed: `pytest` (`9.2.0`), `pytest-asyncio` (`1.5.0`), and `ruff` (`0.17.8`) moved to `backend/requirements-dev.txt` (clears `PYSEC-2026-1845` and removes all dev tools from `backend/Dockerfile` runtime images).
- **Active Temporary Exception (expires `2027-01-24T00:00:00Z`):** `pillow==13.0.0` (`CVE-2026-137940` / `GHSA-rr9w-vmjp-9cg9`, transitive of `python-pptx==1.0.2`, no upstream fix released). Recorded in [`docs/ROLLBACK_AND_OPERATIONS_RUNBOOK.md`](file:///home/antigravity/workspaces/nexora/docs/ROLLBACK_AND_OPERATIONS_RUNBOOK.md) Section 5 (Owner: `Ankit Prasad (Project Owner)`, Approved: `2026-12-25`, Expiry: `2027-01-24T00:00:00Z`). Re-check PyPI for `Pillow>13.0.0` before expiry.

---

## 2. External Staging Services & Credentials (`BLOCKED` — Unconfigured Here)
All staging credentials are unset in this environment (`DATABASE_URL`, `DATABASE_URL_DIRECT`, `CLERK_*`, `R2_*`, `GEMINI_API_KEY`). Execute [`docs/DOCKER_AND_STAGING_VERIFICATION.md`](file:///home/antigravity/workspaces/nexora/docs/DOCKER_AND_STAGING_VERIFICATION.md) Part B against an isolated staging environment:

1. **Neon PostgreSQL (Staging Branch):** Migrate via `DATABASE_URL_DIRECT` to `20261222_0006`, verify pooled `DATABASE_URL` (`sslmode=require`), connection-pool ceiling (`replicas × workers × (pool_size + max_overflow)`), `EXPLAIN (ANALYZE, BUFFERS)`, and live concurrency test.
2. **Clerk + Svix Webhooks:** Verify live Clerk **session tokens** include the `7.x` `cat` header (`cl_B7d4PD111AAA`), valid JWT (`200`) / invalid or wrong-`azp`/wrong-`iss` (`401`), Svix signature (`401` invalid / `413` oversized / idempotent replay), and `APP_ENV=production` startup guardrails.
3. **Cloudflare R2 (Private Bucket):** Private policy, CORS, presigned PUT/GET/DELETE round-trip, and `python -m app.cli.outbox inspect --limit 50 --json` (zero raw `object_key`).
4. **Google Gemini API:** Run `NEXORA_RUN_LIVE_GEMINI_TESTS=1 pytest backend/tests/test_gemini_sdk_contract.py`, verify `gemini-embedding-2` (`1,536`-d) and `gemini-helium` / `gemini-4-neon`.
5. **Remote GitHub Actions CI & `actionlint`:** Repository is local-only (no GitHub remote connected). Push to GitHub and verify `backend-ci.yml` and `frontend-ci.yml` execute green (including direct pull of `nginxinc/nginx-unprivileged:1.27-alpine` in Compose, as our local run reused the already-pulled identical Nginx `1.27.5` runtime inside `nexora-frontend:staging-check` after a transient `429` HEAD rate limit).

---

## 3. Non-Blocking Follow-Up Hardening & Deferred Hygiene
- **`clerk-backend-api 7.3.0` `accepts_token` default:** `AuthenticateRequestOptions.accepts_token` defaults to `['any']` in `7.3.0` (accepts `api_key`, `machine_token`, `m2m_token`, `oauth_token` in addition to `session_token`). `backend/app/core/security.py` was left unchanged to avoid unrequested auth-behavior changes (it still enforces `iss` and `sub`). Consider passing `accepts_token=["session_token"]` in a reviewed follow-up PR if machine/API tokens are not intended for user endpoints.
- **Re-check `CVE-2026-137940` before `2027-01-24T00:00:00Z`:** Upgrade `pillow` once upstream ships a fix and remove `--ignore-vuln CVE-2026-137940` from `.github/workflows/backend-ci.yml` and the runbook.
- **Docker BuildKit notice:** `Dockerfile.frontend` emits `SecretsUsedInArgOrEnv` warnings for `VITE_CLERK_PUBLISHABLE_KEY` (expected — intentionally public Clerk publishable key; zero secret keys exist in image layers).
- **Unused dependencies (deferred):** Backend `slowapi>=0.1.9,<1.0.0` (`0` imports) and frontend `express`, `@google/genai`, `dotenv`, `@types/express`, `autoprefixer`, `esbuild`, `tsx`.
- **`43` backend deprecation warnings:** `Starlette` `HTTP_422_UNPROCESSABLE_ENTITY` / `HTTP_413_REQUEST_ENTITY_TOO_LARGE` / `httpx2`, plus `alembic.ini` `path_separator=os` (`asyncio_default_fixture_loop_scope` warning is now cleared).
- **Transient local PG `lock_timeout` flake observed earlier:** During back-to-back runs prior to adding `finally:` cleanup, `test_live_postgres_multiconnection_rate_limit_concurrency` emitted `OperationalError` (`rate_limiter_pg.py:646`, `lock_timeout_ms=1000`) twice; did not recur across 4 subsequent full back-to-back suite runs (`321/321` each). Track under staging concurrency testing.
- **Non-fatal Vite warnings:** `__dirname` at `vite.config.ts:22:40` and `617.60 kB` JS bundle chunk.
- **Commented-out CSP template** in `deploy/nginx/frontend.conf:24` (customize per staging Clerk/API domain before production).
- **Memory-backend Tier B1 shared `max_keys` limitation** (Option A; staging/production enforce `RATE_LIMIT_BACKEND=postgres`).
- **`.aistudio/` historical artifacts** (`10` files, excluded by `.dockerignore`).
