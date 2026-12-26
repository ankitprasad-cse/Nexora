# NEXORA — Autonomous Execution Log

- **Repository:** `/home/antigravity/workspaces/nexora`
- **Baseline commit:** `40b0731dc12223091f3452f2061e3f70365e580f` (`nexora_final_zip.zip`, SHA-256 `dded2135ce18531c92bfb2dc7a1a6698ca7802b400801fe2b929d9f16036db05`)
- **Target release gate:** `READY FOR STAGING` *(NOT production sign-off)*

---

## Stage 0 — Repository Inventory & Baseline (Completed)
- Extracted archive cleanly (`245` entries, `206` files, `39` dirs).
- Created clean Git baseline on `main`: `40b0731dc12223091f3452f2061e3f70365e580f` (zero real `.env` files or secrets).
- Verified `package.json`, `bun.lock`, `backend/requirements.txt` SHA-256 match M6 report.
- Confirmed `backend/Dockerfile` absent and unrecoverable verbatim from archive or `.aistudio/`.
- Confirmed `134/134` backend `.py` files parse cleanly, `6` linear Alembic migrations (`20261218_0001`–`20261222_0006`), `47/47` FE-BE route parity, `rag_min_similarity_score=0.35`, `docker compose config --quiet` exit `0`.
- Uncovered Ruff failures (`189` lint errors, `43` unformatted files) via read-only `ruff 0.17.5 --no-cache`.

## Stage 1 — Configuration, Guardrails & Documentation
- Clearly annotated `GEMINI_API_KEY` and `APP_URL` in root `.env.example` as AI Studio platform-only.
- Added all `31` missing optional `Settings` fields as commented defaults in `backend/.env.example` (`113/113` documented, `0` missing, `0` extra).
- Added case-insensitive `my_gemini_api_key` placeholder detection in `backend/app/core/config.py`.
- Added strict `RATE_LIMIT_BACKEND == "postgres"` check in `validate_production_startup()` (`backend/app/core/startup.py`) + regression test in `backend/tests/test_phase17_m5_packaging.py`.
- Applied Option A: documented memory-backend Tier B1 shared `max_keys` limitation in `rate_limiter.py`, `deps.py`, and `backend/.env.example` without redesigning limiter internals.
- Updated stale `16`/`19`-table docs/comments (`docs/ARCHITECTURE.md`, `backend/alembic/env.py`, `backend/app/db/base.py`, `backend/app/db/__init__.py`, `backend/README.md`) and added export addendum to `docs/DEPLOYMENT_RUNBOOK.md` and `docs/M6_VERIFICATION_REPORT.md`.
- Committed as `94f5feb`.

## Stage 2 — Frontend Remediation & Verification
- Host Bun (`1.2.14`) failed to parse `bun.lock` (`"lockfileVersion": 2`, `UnknownLockfileVersion`).
- Downloaded official Bun `1.4.5` (`linux-x64`) into conversation scratch dir (outside repo; global Bun untouched) and executed full frontend suite:
  - `bun install --frozen-lockfile`: `PASS` (`265` packages installed; `package.json` & `bun.lock` SHA-256 unchanged; `package-lock.json` absent; `3` postinstall scripts blocked by Bun default).
  - `bun run lint` (`tsc --noEmit`): `PASS` (exit `0`, 0 errors).
  - `bun run test` (`vitest run`): `PASS` (`2` files, `9 passed, 0 failed, 0 skipped`, `2.44s`).
  - `bun run build` (`vite build` v8.4.4): `PASS` (`dist/index.html 1.35 kB`, `assets/index-BIoF89LV.css 39.43 kB`, `assets/index-DKuPVozu.js 617.60 kB` gzip `172.87 kB`; `1.14s`; non-fatal warnings: `__dirname` in `vite.config.ts:22:40` and chunk `> 500 kB`).
  - `bun audit --audit-level=high`: `PASS` (`No vulnerabilities found (checked 342 packages)`).
- Note: Docker Hub pull for `oven/bun:1.4.5-alpine` hit anonymous `429 Too Many Requests` (tracked in blockers if persistent in Stage 8).
- Left `package.json` / `bun.lock` / `vite.config.ts` untouched (zero defects requiring code edits).
- Committed as `ac943c3`.

## Stage 3 — Backend Ruff, Formatting, Tests & Remediation
- Created isolated Python `3.12.16` venv at `backend/.venv` (gitignored) from `backend/requirements.txt` (`pytest 8.4.2`, `pytest-asyncio 0.26.0`, `ruff 0.17.8`, `alembic 1.20.1`, `google-genai 2.34.0`, `pyyaml 6.0.5`). Installed `pip-audit` in separate scratch venv so runtime deps remain clean.
- Offline Alembic single-head check: **`PASS`** (`['20261222_0006']`).
- YAML syntax check (`PyYAML`) on `backend-ci.yml`, `frontend-ci.yml`, `docker-compose.yml`: **`PASS`**.
- `pip-audit -r requirements.txt --strict`: **`FAIL`** (`13` advisories across `3` packages: `pytest 8.4.2` [`PYSEC-2026-1845`, fixed `9.0.3`], `cryptography 43.0.3` [pinned `<44.0.0` by `clerk-backend-api==1.8.0`; `6` unique IDs fixed in `44.0.1`–`49.0.0`], `pillow 13.0.0` [`CVE-2026-137940`, no fix released yet on PyPI; transitive of `python-pptx`]). Left `requirements.txt` untouched pending explicit user approval for major dependency upgrades (`clerk-backend-api` `1.x`→`7.x`, `pytest` `8.x`→`9.x`).
- Initial `pytest -rs` baseline exposed `16` failures (`302 passed, 2 skipped`):
  - `test_errors_and_cors.py:46` — updated production CORS test to set `rate_limit_backend="postgres"` per Stage 1 guardrail.
  - `test_phase16_security_and_consistency.py:246` — updated stale event sequence expectation for Phase 17 M2 post-commit outbox claim/complete commits around `r2.delete`.
  - `test_phase17_m2_outbox.py` — fixed wall-clock claim timestamp after `run_cli(["requeue"])`, replaced nonexistent `DocumentUploadStatus.VERIFIED` with `UPLOADED`, and fixed nonexistent `WorkspaceType.PERSONAL`/`created_by` with `WorkspaceType.PRIVATE`/`owner_id`.
  - `test_phase17_m3_rate_limiting.py` (`9` failures) — updated `_pg_settings()` and two pruning tests from invalid `rate_limit_prune_batch_size=2` to valid `10` (preserving `config.py` `ge=10` constraint).
  - `test_phase17_m4_rag_eval.py:561` — fixed contradictory assertion `abstention_rate == 1.0` → `0.0` when `avg_returned == 1.0`.
  - `test_phase17_m5_packaging.py:123` — separated `cors_origins=/subpath` into a dedicated test verifying both `Settings` `ValidationError` and `startup.py` defense-in-depth via `model_copy`.
  - Remaining `1` failure: `test_dockerfiles_ci_workflows_and_runbooks_follow_m5_security_rules` (`FileNotFoundError: backend/Dockerfile`) — scheduled for Stage 8.
- Ruff remediation: kept `alembic/versions/` byte-for-byte immutable via `extend-exclude`; ignored `B008` (FastAPI `Query()`), `UP042` (`(str, Enum)` semantics), and `UP046`/`UP047` (`requires-python = ">=3.11"`) in `backend/pyproject.toml`; fixed `SIM102`/`SIM105`/`SIM108`/`SIM110`/`SIM114`/`SIM117`/`B009`/`UP012`/`UP017`/`I001`/`E501`/`F401`; formatted `43` files.
- Re-run: `ruff check .` **`PASS`**, `ruff format --check .` **`PASS`**, `pytest -rs`: **`317 passed, 1 failed (backend/Dockerfile), 2 skipped (live PG & live Gemini), 42 deprecation warnings`**.
- Committed as `2ff490b`.

## Stage 4 — Database & Migration Verification (Local PostgreSQL 16.16 + pgvector 0.6.0)
- Installed `postgresql-16` (`16.16`) and `postgresql-16-pgvector` (`0.6.0`) via apt; created local test DB `nexora_test` with `CREATE EXTENSION vector;`.
- `alembic upgrade head`: **`PASS`** (`20261218_0001` → `20261222_0006 (head)`).
- Schema verification: **`PASS`** (`23` tables, `document_chunks.embedding` = `vector(1536)` with HNSW `m=16, ef_construction=64`, `51` `CHECK` constraints, `rate_limit_tier_state` seeded `['A','B1','B2','C','D']`).
- Migration `0006` downgrade guard: **`PASS`** (refused exit `1` when unresolved `failed_terminal` row existed; clean downgrade to `20261218_0005` → re-upgrade to `20261222_0006` succeeded once empty).
- `EXPLAIN (ANALYZE, BUFFERS)` (`psycopg3`, `10,000` seeded rows, `ANALYZE`d, synthetic rows truncated afterward):
  - `key_hmacs` 1-key (`rate_limiter_pg.py:472-489`): **`Index Only Scan using ix_rl_key_hits_lookup`**, `0.058 ms` custom / `0.037 ms` generic (`9` shared hit buffers).
  - `key_hmacs` 2-key (`rate_limiter_pg.py:472-489`): **`Index Only Scan using ix_rl_key_hits_lookup`**, `0.063 ms` custom / `0.050 ms` generic (`22` / `19` shared hit buffers).
  - `global_count` (`1.566–1.742 ms`) & `active_keys` (`3.115–3.310 ms`) used `Seq Scan` in single-tier synthetic seed (`100%` `tier='A', key_scope='user'`).

## Stage 5 — Authentication, Security & Tenant-Isolation Verification
- `pytest -v -rs` across `test_auth_rbac_isolation.py`, `test_security_and_tokens.py`, `test_webhook_idempotency.py`, `test_webhook_body_limit.py`, `test_phase16_security_and_consistency.py`, `test_errors_and_cors.py`: **`39 passed, 0 failed, 0 skipped`**.

## Stage 6 — AI, RAG, Document Processing & Knowledge Graph Verification
- `pytest -rs` across all 16 AI/RAG/ingestion/study-tools/KG/Gemini suites: **`109 passed, 0 failed, 1 skipped`** (`test_gemini_sdk_contract.py:397` requires `NEXORA_RUN_LIVE_GEMINI_TESTS=1` → `BLOCKED`).
- Offline `python -m app.cli.rag_eval validate` & `evaluate` (`mode=hybrid`, thresholds `0.25..0.50`, `rag_min_similarity_score=0.35` preserved): **`PASS`**.

## Stage 7 — Rate Limiting, Reliability & Live PG Concurrency Verification
- `pytest -v -rs` with `TEST_DATABASE_URL` set across `test_phase17_m2_outbox.py`, `test_storage_deletion.py`, `test_rate_limiter.py`, `test_phase17_m3_rate_limiting.py`: **`37 passed, 0 failed, 0 skipped`** (**including** `test_live_postgres_multiconnection_rate_limit_concurrency`).
- Live PG 2-replica shared rate-limit simulation (`limit=4` across 2 registries): **`PASS`** (`[True, True, True, True, False, False]`).
- Live PG HMAC dual-key rotation continuity (`v1` → `v2`): **`PASS`**.
- Live PG fail-closed `503` on broken DB DSN: **`PASS`**.
- Live PG `app.cli.outbox inspect --limit 50 --json` (zero raw `object_key` leakage): **`PASS`**.

## Stage 8 — Docker, Nginx, CI/CD & Infrastructure Remediation
- Reconstructed `backend/Dockerfile` strictly from verified repository contracts (`test_phase17_m5_packaging.py:475-488`, `docker-compose.yml:41-80`, `.github/workflows/backend-ci.yml:96-105`, `docs/DEPLOYMENT_RUNBOOK.md`, `docs/M6_VERIFICATION_REPORT.md`):
  - Two-stage `python:3.12-slim@sha256:df5f432ededef71dda68841d1e57f631b2427541ac6cce5cf65da41745d3f76` (`builder` + `runtime` with `/opt/venv`).
  - Non-root `USER 10001:10001`, `UVICORN_WORKERS=2`, `UVICORN_GRACEFUL_SHUTDOWN_SECONDS=15`, `EXPOSE 8000`, `/api/v1/health/live` healthcheck, `exec uvicorn app.main:app ...`, zero `COPY .env`, zero placeholders.
  - Caught and fixed a 1-character typo in the `python:3.12-slim` digest during initial write before syncing programmatically against `test_phase17_m5_packaging.py` / `docs/M6_VERIFICATION_REPORT.md`.
- `pytest -v -rs backend/tests/test_phase17_m5_packaging.py`: **`44 passed, 0 failed, 0 skipped`**.
- `H3` pin verification: **`7/7` Docker image lines pinned**, **`11/11` GitHub Actions `uses:` lines pinned** to 40-char SHAs + `# vX.Y.Z`, **`0` leftover `VERIFY-*-BEFORE-MERGE` placeholders** outside negative test assertions.
- `docker compose -f docker-compose.yml config --quiet`: **`PASS`** (exit `0`).
- Docker Hub anonymous pulls returned **`429 Too Many Requests`** from this shared VM IP (`python:3.12-slim`, `oven/bun:1.4.5-alpine`, `nginxinc/nginx-unprivileged:1.27-alpine`). Therefore `docker build` (backend & frontend), `imagetools inspect`, `nginx >= 1.27.3` + `nginx -t`, non-root runtime UID checks, and 2-replica Compose smoke stack are honestly marked **`BLOCKED`**.

## Stage 9 — Staging Readiness & External Integration Verification
- Local staging-mode contract test (in-process `TestClient`, live local PG `16.16` `nexora_test`, unconfigured Clerk/R2/Gemini):
  - `GET /api/v1/health/live` → **`200 ok`** (`PASS`).
  - `GET /api/v1/health` → **`200 ok` (`database="connected"`)** (`PASS`).
  - `GET /api/v1/health/ready` → **`503 degraded`** (`database="connected"`, `clerk_auth`/`cloudflare_r2`/`gemini_api` = `"unconfigured"`) (`PASS`).
  - Clean lifespan startup & shutdown verified (`Shutdown complete for Nexora API`).
- Live staging Neon, Clerk JWT/Svix, Cloudflare R2, and Google Gemini checks: **`BLOCKED`** (credentials unset).

## Stage 10 — Final Comprehensive Regression Audit
- Backend Ruff (`Cwd=backend`): `ruff check .` **`PASS`** (`All checks passed!`), `ruff format --check .` **`PASS`** (`129 files already formatted`).
- Full backend `pytest -rs` (with `TEST_DATABASE_URL` pointing to migrated local PG `16.16` + `pgvector 0.6.0`): **`319 passed, 0 failed, 1 skipped` (live Gemini only), `42` deprecation warnings** (`16.70s`).
- Frontend (Bun `1.4.5`): `bun run lint` **`PASS`**, `bun run test` **`9 passed (9)`**, `bun audit --audit-level=high` **`PASS` (`0` vulnerabilities across `342` packages)**.
- Immutable boundaries verified zero-diff vs baseline `40b0731dc12223091f3452f2061e3f70365e580f`: `backend/alembic/versions/`, `package.json`, `bun.lock`, `backend/requirements.txt`.
- `rag_min_similarity_score` confirmed **`0.35`** (`backend/app/core/config.py:185`).
- `package-lock.json` confirmed absent; original `nexora_final_zip.zip` SHA-256 unchanged (`dded2135ce18531c92bfb2dc7a1a6698ca7802b400801fe2b929d9f16036db05`).
- Final verdict recorded in `NEXORA_FINAL_VERIFICATION_REPORT.md`: **`NOT READY FOR STAGING`** (honest gate: local code & PG tests pass, blocked by `pip-audit` `FAIL`, Docker Hub `429`, and unconfigured external staging services).

---

## Final Blocker Remediation Investigation (No Dependency Upgrades Applied — Approval Required)
- **Strict scope honored:** Zero edits to `backend/requirements.txt`, `package.json`, `bun.lock`, `backend/alembic/versions/`, `.github/workflows/`, `backend/app/`, or `backend/tests/`. Verdict remains **`NOT READY FOR STAGING`**.
- **Exact `pip-audit --format json --desc on` breakdown (`13` rows = `8` unique advisories + `5` duplicates):**
  - `cryptography==43.0.3` (`10` rows, `6` unique): `PYSEC-2026-1284` (`CVE-2024-12797`, `GHSA-79v4-65xg-pq4g`, fix `44.0.1`, dup), `PYSEC-2026-2141` (`CVE-2026-26007`, `GHSA-r6ph-v2qm-q3c2`, fix `46.0.5`, dup), `PYSEC-2026-35` (`CVE-2026-34073`, `GHSA-m959-cc7f-wv43`, fix `46.0.6`, dup), `GHSA-537c-gmf6-5ccf` (fix `48.0.1`), `PYSEC-2026-3553` (`CVE-2026-69249`, `GHSA-jwv3-5hgf-82ww`, fix `49.0.0`, dup), `PYSEC-2026-3554` (`CVE-2026-69248`, `GHSA-m2h6-j472-rp4c`, fix `49.0.0`).
  - `pytest==8.4.2` (`2` rows, `1` unique): `PYSEC-2026-1845` (`CVE-2025-71176`, `GHSA-6w46-j5rx-g56g`, fix `9.0.3`, dup).
  - `pillow==13.0.0` (`1` row, `1` unique): `CVE-2026-137940` (`GHSA-rr9w-vmjp-9cg9`, **no upstream fix available**; `13.0.0` is latest on PyPI).
- **PyPI `clerk-backend-api` compatibility matrix (verified live against `pypi.org` JSON API):**
  - `1.8.0`–`2.1.0`: `cryptography<44.0.0,>=43.0.1`
  - `2.2.0`–`3.0.0`: `cryptography<45.0.0,>=44.0.1`
  - `3.3.1`–`4.2.0`: `cryptography<46.0.0,>=45.0.0`
  - `5.0.0`–`6.0.0`: `cryptography<47.0.0,>=45.0.0`
  - `6.0.1`: `cryptography<49.0.0,>=45.0.0`
  - `7.0.0`: `cryptography<51.0.0,>=45.0.0` *(minimum version unlocking `cryptography>=49.0.0`)*
  - `7.3.0` (latest): `cryptography<51.0.0,>=50.0.0`, `pydantic>=2.11.2`, `httpx>=0.28.1`, `pyjwt<3.0.0,>=2.9.0`, `requires_python>=3.10` (installed in `.venv`: `pydantic 2.14.4`, `httpx 0.29.0`, `pyjwt 2.15.1`, Python `3.12.16`).
  - Zero direct `cryptography` imports in `backend/app/`. Clerk SDK usage is isolated to `backend/app/core/security.py:85,87,132,144,147,197`. Stopped without upgrading (`1.x`→`7.x` requires user approval).
- **`pytest` & `pytest-asyncio` compatibility + scratch-venv dry-test:**
  - `pytest-asyncio 0.26.0` & `1.0.0` require `pytest<9,>=8.2`; `pytest-asyncio 1.5.0` requires `pytest>=8.4`.
  - Scratch venv (`pytest 9.2.0`, `pytest-asyncio 1.5.0`, same `sqlalchemy 2.1.10`, `psycopg 3.3.11`): full suite ran **`318 passed, 1 failed, 1 skipped, 42 warnings in 19.43s`** (`asyncio_default_fixture_loop_scope` warning added).
  - Root cause of the `1` failure (`test_live_postgres_multiconnection_rate_limit_concurrency`, `backend/tests/test_phase17_m3_rate_limiting.py:748-781`): **pre-existing test-isolation gap** — the test writes `5` `tier='B1'` rows (`global_limit=5`, `300s` window) without cleaning up in `finally:`, so re-running within `300s` returns `0 == 5` on **both** `pytest 8.4.2` and `pytest 9.2.0`. After `TRUNCATE rate_limit_admissions, rate_limit_key_hits;`, `pytest 9.2.0` **`1 passed in 0.33s`**. Note: two back-to-back runs (immediately after canceling a stalled run and once immediately after `TRUNCATE`) emitted `OperationalError` from `rate_limiter_pg.py:646` (`lock_timeout_ms=1000`); track for staging load verification.
  - Documented `L8` (`backend/requirements-dev.txt`) split plan touching `backend/requirements.txt`, `backend/requirements-dev.txt`, `backend/Dockerfile:21-22`, `.github/workflows/backend-ci.yml:55-63,83`, `backend/tests/test_phase17_m5_packaging.py:534-536`, `docs/ROLLBACK_AND_OPERATIONS_RUNBOOK.md:87`, and `backend/README.md:61`.
- **`pillow==13.0.0` (`CVE-2026-137940` / `GHSA-rr9w-vmjp-9cg9`) reachability & mitigation review:**
  - `python-pptx 1.0.2` (latest) requires `Pillow>=3.3.2`. `import pptx` loads `PIL.Image` (`pptx/parts/image.py:10`) and `PIL.ImageFont` (`pptx/text/layout.py:7`), **not** `PIL.ImageMath` (`ImageMath loaded: False`).
  - Zero direct `PIL` imports in `backend/app/`. `_extract_pptx()` (`backend/app/services/document_parser.py:382-455`) reads only text frames, tables, and speaker notes — no image decoding, no `ImageMath`, no TIFF upload allowed.
  - Existing controls: `.pdf/.docx/.pptx/.txt/.md` allowlist, MIME/OOXML/ZIP-bomb caps (`MAX_ZIP_ENTRIES=2000`, `MAX_ZIP_UNCOMPRESSED_BYTES=100 MiB`, `MAX_ZIP_COMPRESSION_RATIO=100.0`, `file_validation.py:29-39,65-68`), `max_upload_size_mb=25` (`config.py:81`), `ingestion_max_pptx_slides=300` (`config.py:205`), non-root `USER 10001:10001` (`backend/Dockerfile:44`), `read_only: true` + `tmpfs: /tmp:size=128m,nosuid,noexec` + `no-new-privileges:true` + `cap_drop: ALL` (`docker-compose.yml:62-68`).
- **Prepared authenticated-runner Docker & staging checklist:** Created `docs/DOCKER_AND_STAGING_VERIFICATION.md` (Parts A.0–A.8 & B.1–B.5). All Docker/Nginx/Compose and external staging checks remain honestly `BLOCKED`.
- **Invariants verified unchanged:** `backend/alembic/versions/`, `package.json`, `bun.lock`, `backend/requirements.txt` zero diff vs `40b0731`; `rag_min_similarity_score == 0.35` (`backend/app/core/config.py:185`); `nexora_final_zip.zip` SHA-256 `dded2135ce18531c92bfb2dc7a1a6698ca7802b400801fe2b929d9f16036db05`.
- **Regression note:** No source/dependency edits were made in this investigation pass; Stage 10 regression results (`319/319` executed backend tests, Ruff clean, frontend `9/9`, `bun audit` clean) remain the latest baseline and **must be re-run after approved dependency edits**.

---

## Final Blocker Remediation Execution (Stages A–G — Approved Decisions Applied)
- **Reference archive check:** Confirmed `Nexora_Clean_For_Antigravity.zip` (SHA-256 `27516796306aa760c341a83a7fb22a025d0bb98430d6891a3e66991824e796d4`) had `0` diffs vs workspace commit `e3e3803`.
- **Stage A — Dependency split (`L8`) & major upgrades:**
  - Updated `backend/requirements.txt`: `clerk-backend-api>=1.4.0,<2.0.0` → `>=7.0.0,<8.0.0`; removed `pytest`, `pytest-asyncio`, `ruff`.
  - Created `backend/requirements-dev.txt` (`-r requirements.txt`, `pytest>=9.0.3,<10.0.0`, `pytest-asyncio>=1.5.0,<2.0.0`, `ruff>=0.8.0,<1.0.0`).
  - Reinstalled in `backend/.venv`: `clerk-backend-api 7.3.0`, `cryptography 50.0.2`, `pytest 9.2.0`, `pytest-asyncio 1.5.0`, `ruff 0.17.8`, `fastapi 0.168.5`, `markdown 3.11.5`, `pillow 13.0.0`, `python-pptx 1.0.2`, `pydantic 2.14.4`, `httpx 0.29.0`, `pyjwt 2.15.1`, `svix 1.99.1`.
- **Stage B — `clerk-backend-api 7.3.0` compatibility check:**
  - Verified signatures & models for `Clerk(bearer_auth=...)`, `AuthenticateRequestOptions`, `Clerk.authenticate_request`, `Clerk.users.get`, `RequestState`, `User`, and `EmailAddress`.
  - Verified offline RS256 JWT handling (valid session JWT with header `cat: cl_B7d4PD111AAA`, expired → `'TokenVerificationErrorReason.TOKEN_EXPIRED'`, wrong `azp`, wrong `aud`, default no-`aud`, and `accepts_token=["session_token"]`).
  - Left `backend/app/core/security.py` untouched (100% API compatible; noted `7.x` `cat` header check and `accepts_token=['any']` default in blockers for staging review).
- **Stage C — Pytest config & test hygiene:**
  - Added `asyncio_default_fixture_loop_scope = "function"` in `backend/pyproject.toml` (cleared `PytestDeprecationWarning`).
  - Added `start_max_id`-scoped `try: ... finally:` cleanup in `test_live_postgres_multiconnection_rate_limit_concurrency` (`backend/tests/test_phase17_m3_rate_limiting.py`).
- **Stage D — CI, packaging tests & docs:**
  - Updated `.github/workflows/backend-ci.yml` (`cache-dependency-path` multiline, `pip install -r requirements-dev.txt`, `pip-audit -r requirements.txt --strict --ignore-vuln CVE-2026-137940` with runbook/expiry comment; all 40-char SHAs preserved).
  - Updated `backend/tests/test_phase17_m5_packaging.py` assertions for `requirements-dev.txt` split, clean runtime `requirements.txt`/`Dockerfile`, and exact `pip-audit` command.
  - Updated `docs/ROLLBACK_AND_OPERATIONS_RUNBOOK.md` Section 5 (dev/CI note + approved `<= 30d` exception row for `CVE-2026-137940`, Owner: `Ankit Prasad (Project Owner)`, Approved: `2026-12-25`, Expiry: `2027-01-24T00:00:00Z`).
  - Updated `backend/README.md` dev setup to `pip install -r requirements-dev.txt`.
  - Fixed 63-char `python:3.12-slim` digest typo at `docs/DOCKER_AND_STAGING_VERIFICATION.md:35`.
  - Confirmed `backend/Dockerfile` installs only `requirements.txt`.
- **Stage E — Additional real bugs caught & fixed during live verification:**
  1. `backend/app/db/session.py:172-199`: fixed wakeup race in `run_in_tracked_daemon_thread()` (decrement `_active_worker_threads` before `loop.call_soon_threadsafe(notify)`), eliminating intermittent `assert 1 == 0` in `test_tracked_daemon_thread_wraps_non_exception_base_exception`.
  2. `docker-compose.yml:191-199`: fixed `proxy_net` IPAM collision (`Address already in use` on `172.28.10.2`) by adding `ip_range: 172.28.10.128/25` so dynamic containers cannot claim `reverse-proxy`'s static IP.
  3. **Critical PG bug:** `backend/app/models/{knowledge,chat,graph_and_audit,identity}.py` — all `10` `SAEnum(..., native_enum=True)` columns lacked `values_callable`, causing SQLAlchemy to send uppercase member names (`'PENDING'`, `'EXTRACTING'`, `'EMBEDDING'`) to lowercase PostgreSQL enums (`psycopg.errors.InvalidTextRepresentation` caught in live Compose recovery sweeper logs). Added `values_callable=lambda enum_cls: [e.value for e in enum_cls]` on all `10` columns + offline and live-PG regression tests in `backend/tests/test_migrations.py`.
- **Stage E — Final local regression results:**
  - `pip-audit -r requirements.txt --strict --ignore-vuln CVE-2026-137940`: **`No known vulnerabilities found, 1 ignored` (exit `0`)**.
  - `pip-audit -r requirements-dev.txt --strict --ignore-vuln CVE-2026-137940`: **`No known vulnerabilities found, 1 ignored` (exit `0`)**.
  - `ruff check .` (`Cwd=backend`): **`All checks passed!`**. `ruff format --check .`: **`129 files already formatted`**.
  - Offline Alembic single head: **`['20261222_0006']`**. `backend/alembic/versions/` zero diff vs `40b0731`.
  - Full `pytest -rs` (local PG16+`pgvector`, back-to-back): Run 1 **`321 passed, 0 failed, 1 skipped, 43 warnings in 13.88s`**, Run 2 **`321 passed, 0 failed, 1 skipped, 43 warnings in 13.71s`**; `rate_limit_admissions` = `0` rows after both runs.
  - PyYAML (`backend-ci.yml`, `frontend-ci.yml`, `docker-compose.yml`) & `docker compose config --quiet`: **`PASS`**.
  - Frontend (Bun `1.4.5`): `lint` `PASS`, `test` `9/9` (`3.81s`), `build` `PASS` (`1.49s`), `bun audit --audit-level=high` `0` vulns across `342` pkgs; `package.json` & `bun.lock` zero diff vs `40b0731`; `package-lock.json` absent.
- **Stage F — Docker verification & staging status:**
  - `docker buildx imagetools inspect`: **`5/5` unique pinned OCI indexes `PASS`** (`linux/amd64` + `linux/arm64`).
  - `docker build`: `nexora-backend:staging-check` (rebuilt after enum fix) & `nexora-frontend:staging-check` **`PASS`**.
  - Non-root UIDs: backend `10001:10001`, frontend `101`; dev tools (`pytest`, `pytest-asyncio`, `ruff`) **absent** in backend image; zero secrets in image layers/`docker history`.
  - Nginx inside container: **`nginx/1.27.5`** (`>= 1.27.3`); `frontend.conf` & `reverse-proxy.conf` both `syntax is ok` / `test is successful`.
  - Live 5-service Compose smoke (`--profile local-db`, `reverse-proxy` reused cached `nexora-frontend:staging-check` Nginx `1.27.5` after transient `429` HEAD on direct `nginxinc/nginx-unprivileged` pull): all `5` services `healthy`, migrated `0001`→`0006`, port isolation (`127.0.0.1:8080` only), IPs `.2`/`.129`/`.130`, `/healthz` `200`, `/` `200`, `/health/live` `200`, `/health` `200`, `/health/ready` `503` (1 hit, zero retry), LB `6/6` (post-recovery `3/3`), `resolve_client_ip` XFF spoofing check `PASS`, `/api/v1/users/me` failover `401` during `restart backend-1`, **`ZERO` `ERROR` / `InvalidTextRepresentation` in logs**, graceful `stop backend-1` **`2s` (`< 35s`), exit `0`**, clean teardown.
  - External staging env vars (`DATABASE_URL`, `DATABASE_URL_DIRECT`, `CLERK_*`, `R2_*`, `GEMINI_API_KEY`): **all `UNSET`** → Part B **`BLOCKED`**.
- **Verdict:** **`CODE & AUDIT READY — BLOCKED ONLY ON EXTERNAL STAGING EXECUTION`**.


