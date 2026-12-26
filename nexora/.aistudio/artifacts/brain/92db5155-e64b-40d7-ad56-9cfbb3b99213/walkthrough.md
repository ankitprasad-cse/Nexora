# Nexora Phase 16 — Verification Walkthrough & Local Runbook

Phase 16 hardening, rate limiting, test alignment, and frontend test setup are complete with **zero database migrations added** (Alembic head remains **`20261218_0005`**, migrations `0001`–`0005` untouched, no migration `0006`, Phase 17 not started).

---

# Security Summary

**Reviewed Files**: 26 backend and frontend core modules, endpoints, models, and test files
**Issues Resolved**: 8

### Issues Resolved

| Area | File | Line | What Was Happening | Impact | Status | How It Was Fixed |
|---|---|---|---|---|---|---|
| Duplicate Domain & Model Definitions | `backend/app/models/enums.py`, `backend/app/models/knowledge.py`, `backend/app/api/deps.py`, `backend/app/services/document_service.py` | 60, 144, 277, 24 | Duplicate enum keys (`GraphNodeType`), duplicated `graph_*` columns, duplicate dependency definition, and duplicate imports from prior merges could prevent clean backend startup or schema registration. | High | Fixed | Removed all duplicate declarations and verified zero module/class duplicates across `backend/app` via AST scan. |
| Unbounded Webhook Stream Buffering | `backend/app/api/v1/endpoints/webhooks.py`, `backend/app/core/webhook_body.py` | 29 | Clerk webhook buffered the full request body into memory via `request.body()` before checking payload size or verifying Svix signatures. | High | Fixed | Added incremental `request.stream()` byte-limit enforcement (`clerk_webhook_max_body_bytes = 262144`) checking `Content-Length` strictly as a fast guard and aborting mid-stream with `413` before buffering, Svix verification, or DB access. |
| Missing Tiered API Rate Limiting | `backend/app/core/rate_limiter.py`, `backend/app/api/deps.py`, `backend/app/api/v1/endpoints/*.py` | — | Only the Gemini probe had cooldown protection; chat, study tools, graph extraction, search, uploads, invitations, and webhooks had no throttling. | High | Fixed | Added five independent in-process sliding-window limiters (**A**, **B1 invitations**, **B2 webhooks**, **C compute/uploads**, **D general**), each with its own store, global aggregate window, `threading.Lock`, `max_keys` cap, expired-only reclamation, fail-closed `429` + `Retry-After` on active-key saturation, and atomic check-then-mutate accounting. |
| Lock-Held R2 Deletion & Unbounded Storage Timeouts | `backend/app/services/document_service.py`, `backend/app/services/r2_storage.py`, `backend/app/services/storage_deletion.py` | 606, 46 | Deleting a document called R2 before DB commit while holding `workspace`/`document` row locks, with no explicit S3 `connect_timeout`/`read_timeout`. A DB rollback after R2 delete caused irreversible blob loss, and slow storage stalled workspace writes. | High | Fixed | Switched `delete_document` and `cleanup_stale_uploads` to DB-commit first (preserving `workspace → document → job` lock order, zero network I/O under locks), added explicit `connect_timeout=3s` / `read_timeout=5s` (`max_attempts=1` in botocore), and ran up to 3 bounded post-commit retries with secret-free `r2.orphan_cleanup_pending` logging (`object_key_sha256` hash only). |
| Permissive Cookie-Origin Check | `backend/app/core/security.py` | 73 | When `clerk_authorized_parties` was empty, the cookie-authenticated mutation origin check allowed any non-empty `Origin` header. | Medium | Fixed | Tightened check to reject cookie-authenticated mutations whenever `Origin` is missing or not explicitly in the allowed list, regardless of list emptiness. |
| Missing Privacy & Cache Headers | `backend/app/core/middleware.py` | 46 | Sensitive `/api/v1/*` responses lacked explicit `Cache-Control: no-store` and `Referrer-Policy` headers. | Medium | Fixed | Added `Referrer-Policy: strict-origin-when-cross-origin`, `Cache-Control: no-store` on `/api/v1/*` (excluding `/api/v1/health`), and CORS exposure of `Retry-After` and `X-RateLimit-*` headers (without adding frame-blocking headers). |
| Frontend AI Timeout & Stale Copy | `src/lib/api.ts`, `src/lib/services.ts`, `backend/app/main.py` | 18, 51, 69 | Default `15s` client timeout could cut off valid synchronous Gemini calls (`60s` backend limit); `429` `Retry-After` headers were not surfaced; stale Phase 4 wording remained. | Low | Fixed | Added `AI_REQUEST_TIMEOUT_MS = 65_000` on AI generation/probe calls, parsed `Retry-After` on `429` errors, and refreshed API/OpenAPI descriptions. |
| External Service Verification | All 4 integrations | — | Clerk, Neon PostgreSQL, Cloudflare R2, and Google Gemini cannot be verified live from this container and remain **unconfirmed** locally. | Medium | Needs Follow-Up | Added safe boolean-only presence check commands in the local Windows runbook below before running any live smoke tests. |

### Safeguards Verified

| Area | File | How It's Protected |
|---|---|---|
| API Keys & Secrets | `backend/app/core/config.py` | All credentials use `SecretStr`, never appear in frontend bundles, and are checked strictly via boolean presence flags. |
| Database Queries & Provenance | `backend/app/models/knowledge.py`, `backend/app/models/graph_and_audit.py` | Parameterized SQLAlchemy queries, composite `(workspace_id, document_id, id)` foreign keys preventing cross-document provenance mismatches, and zero migration `0006`. |
| Access Control & Isolation | `backend/app/api/deps.py` | Clerk JWT verification runs before opening a DB session; workspace membership/RBAC gates all tenant routes; private chat threads remain owner-only. |
| Frontend Rendering | `src/` | Verified zero `dangerouslySetInnerHTML`, `.innerHTML =`, `window.alert(`, or `window.open(` calls across all TypeScript/TSX files. |
| Dependency Security | `bun.lock` | `bun audit` checked 342 packages and reported **0 vulnerabilities**. |

---

## PoC Verification

### 1. Oversized Webhook Payload with Missing or Misleading `Content-Length`

#### Summary
| Field | Value |
|---|---|
| Issue Type | Unbounded request body buffering before signature check |
| Impact | High |
| Affected File | `backend/app/api/v1/endpoints/webhooks.py` / `backend/app/core/webhook_body.py` |
| Test Scenario | Streamed payload totaling 60 bytes sent with spoofed header `Content-Length: 10` (or missing `Content-Length`) against `max_bytes=50`, followed by a trailing chunk. |

#### How It Was Fixed
Replaced `await request.body()` with `read_body_with_limit(request.stream(), ...)` enforcing strict `Content-Length` parsing plus cumulative byte counting **before** appending each chunk.

#### Step-by-Step Trace
| Step | What Happens in the Code | Outcome |
|---|---|---|
| 1 | Oversized chunked/spoofed body arrives at `/api/v1/webhooks/clerk` | Passes fast `Content-Length` header check (only if valid and `<= max_bytes`) |
| 2 | `read_body_with_limit` pulls chunk 1 (30 bytes), then chunk 2 (30 bytes) | `total_bytes + len(chunk) > 50` triggers before `buffer.extend(chunk)` |
| 3 | Raises `BodyLimitError(413, "PAYLOAD_TOO_LARGE")`, mapped to `PayloadTooLargeError` | **Handled Safely** — trailing chunk never consumed, Svix and DB never called |

#### Conclusion
**Fix Verified** — Proven directly by `test_webhook_body_limit.py` (6/6 passing) and traced on `webhooks.py`.

---

### 2. Rate-Limiter Bypass via Key Churn & Cross-Endpoint Interference

#### Summary
| Field | Value |
|---|---|
| Issue Type | Rate-limit eviction reset & shared bucket contention |
| Impact | High |
| Affected File | `backend/app/core/rate_limiter.py` / `backend/app/api/deps.py` |
| Test Scenario | Fill Tier B2 (`max_keys=2`) with active keys, submit churned unseen key `k4_churn`, re-test throttled key `k1`, and call Tier B1 invitation acceptance. |

#### How It Was Fixed
Separated all five tiers (**A, B1, B2, C, D**) into independent instances with dedicated locks, global aggregate windows, expired-only bucket reclamation, and atomic check-then-mutate updates.

#### Step-by-Step Trace
| Step | What Happens in the Code | Outcome |
|---|---|---|
| 1 | `k4_churn` arrives while all `max_keys` slots hold active unexpired windows | Expired-only sweep finds zero reclaimable buckets |
| 2 | `len(_buckets) + new_keys_needed > max_keys` returns `429 capacity_exhausted` | No bucket created, no active bucket evicted, global count untouched |
| 3 | Immediate retry of `k1` and call to Tier B1 (`check_invitation_accept`) | `k1` stays `429 per_key_limit`; Tier B1 remains fully unaffected |

#### Conclusion
**Fix Verified** — Proven directly by `test_rate_limiter.py` (7/7 passing, including dual-key rejection invariance and 40-thread concurrency parity).

---

### 3. Document Deletion During DB Failure or R2 Outage

#### Summary
| Field | Value |
|---|---|
| Issue Type | Cross-system delete inconsistency & lock contention |
| Impact | High |
| Affected File | `backend/app/services/document_service.py` / `backend/app/services/storage_deletion.py` / `backend/app/services/r2_storage.py` |
| Test Scenario | (a) DB commit raises during `delete_document`; (b) DB commit succeeds while R2 fails persistently across all 3 attempts. |

#### How It Was Fixed
Reordered `delete_document` and `cleanup_stale_uploads` to commit DB changes first under strict `workspace → document → job` lock order (zero network I/O inside locks), then delete from R2 with explicit timeouts (`connect=3s`, `read=5s`), up to 3 bounded retries, and SHA-256-hashed orphan warning logs.

#### Step-by-Step Trace
| Step | What Happens in the Code | Outcome |
|---|---|---|
| 1 | Scenario (a): `session.commit()` throws before Phase B | `session.rollback()` runs; `r2.delete_object` is never called (zero blob loss) |
| 2 | Scenario (b): DB commits and releases row locks | `delete_object_with_retry` runs 3 bounded attempts with exponential backoff |
| 3 | All attempts fail due to persistent outage | Emits `event=r2.orphan_cleanup_pending` with `object_key_sha256` (raw key omitted) |

#### Conclusion
**Fix Verified** — Retry/backoff/orphan alerting verified in `test_storage_deletion.py` (4/4 passing); DB-rollback and lock-order tests written in `test_phase16_security_and_consistency.py` for local `pytest` execution.

---

## Verification Results (Strict Separation)

### 1. Executed & Passing in This Container
- `python3 -m compileall -q backend/app backend/alembic backend/tests` — **PASS**
- AST duplicate symbol scan across `backend/app` — **PASS (`0` duplicates)**
- Alembic migration directory check (`0001`–`0005`, head `20261218_0005`, no `0006`) — **PASS**
- Line length (`<=100` chars) check on all 20 created/modified Python files — **PASS**
- Static security & deprecated Gemini model scan across `backend/app` and `src/` — **PASS**
- `backend/tests/test_rate_limiter.py` — **7/7 PASS**
- `backend/tests/test_webhook_body_limit.py` — **6/6 PASS**
- `backend/tests/test_storage_deletion.py` — **4/4 PASS**
- `backend/tests/test_graph_grounding.py` — **4/4 PASS**
- `backend/tests/test_study_tools_grounding.py` — **6/6 PASS**
- Phases 11–12 grounding import check (`rag_grounding`, `general_chat_prompt`) — **PASS**
- `npm test` (Vitest + React Testing Library: `helpers.test.ts`, `components.test.tsx`) — **2/2 files, 9/9 tests PASS**
- `bun audit` — **0 vulnerabilities (342 packages checked)**
- `compile_applet` (`vite build`) — **PASS**
- `lint_applet` (`tsc --noEmit`) — **PASS**

### 2. Written / Updated — Not Executable in This Container (Requires Local Python Venv)
This container does not have `pytest`, `ruff`, `alembic`, `fastapi`, `sqlalchemy`, `pydantic`, `boto3`, `clerk-backend-api`, `google-genai`, or PostgreSQL installed:
- `backend/tests/test_migrations.py` (updated for `20261218_0005` head and provenance migration assertions)
- `backend/tests/test_models_and_schema.py` (updated for 19 tables, composite FKs, `legacy_unverified`, and unique `GraphNodeType` members)
- `backend/tests/test_phase16_security_and_consistency.py` (new FastAPI/service tests for headers, cookie origin, webhook pre-Svix/pre-DB `413`, Tier B1/B2 endpoint isolation, R2 client timeouts, DB rollback safety, and `workspace → document → job` + commit-before-delete order)
- Remaining Phases 1–15 `pytest` suites, `ruff check .`, and `pip-audit`

### 3. Live External Services — All Unconfirmed
All four external services are **unconfirmed** until checked with safe boolean-only presence checks and live smoke tests on your local Windows environment:
- **Clerk Authentication** — Unconfirmed
- **Neon PostgreSQL + pgvector** — Unconfirmed (also gates live Alembic `0001 → 0005 → 0004 → 0005`, composite FK mismatch rejection, and HNSW/GIN plan verification)
- **Cloudflare R2** — Unconfirmed (gates live upload/verify/delete round-trip)
- **Google Gemini API** — Unconfirmed (gates live Interactions API, embeddings, and `rag_min_similarity_score` calibration)

### Unresolved / Deferred Items (Documented Honestly)
- **Durable R2 orphan-deletion outbox:** A crash *between* DB commit and post-commit R2 delete leaves a residual orphan-blob risk because migration `0006` is prohibited in Phase 16. Add a durable `pending_storage_deletions` outbox table + periodic sweeper in an approved Phase 17 migration.
- **Multi-instance rate limiting:** Current sliding-window limiters are per-process and reset on restart. Pair with proxy/edge or shared-store limits for horizontally scaled production deployments in Phase 17.
- **`rag_min_similarity_score = 0.35`:** Still an uncalibrated heuristic pending a live Neon + Gemini corpus evaluation set.

---

## Exact Local Windows Verification Runbook (PowerShell)

Run from the repository root (`.venv` activated inside `backend\` for Python commands):

### 1. Safe Boolean-Only Environment Check (Never Prints Secrets)
```powershell
cd backend
.\.venv\Scripts\python.exe -c "from app.core.config import get_settings; s = get_settings(); print({k: bool(v) for k, v in [('clerk', s.is_clerk_configured), ('clerk_webhook', s.is_clerk_webhook_configured), ('database', s.is_database_configured), ('r2', s.is_r2_configured), ('gemini', s.is_gemini_configured)]})"
```

### 2. Backend Tests, Lint & Dependency Audit
```powershell
.\.venv\Scripts\pytest.exe -v
.\.venv\Scripts\ruff.exe check .
.\.venv\Scripts\python.exe -m pip_audit
```

### 3. Frontend Audit, Tests, Typecheck & Build
```powershell
cd ..
bun audit
npm test
npm run lint
npm run build
```

### 4. Database Migration Chain Check (ONLY Once Postgres/Neon Is Confirmed)
```powershell
cd backend
.\.venv\Scripts\alembic.exe heads
.\.venv\Scripts\alembic.exe upgrade head
.\.venv\Scripts\alembic.exe downgrade 20261218_0004
.\.venv\Scripts\alembic.exe upgrade head
```

### 5. Live Service Smoke Checklist (Run ONLY for Services Returning `True` in Step 1)
- **Clerk:** Confirm `GET /api/v1/users/me` returns `401` with no token, `401` with expired/malformed token, `200` with valid session token, and `403` when accessing another user's workspace ID.
- **Neon + Clerk:** Confirm composite provenance rejection by attempting to insert a mismatching `(workspace_id, document_id, chunk_from_other_doc)` row directly in SQL (must fail FK constraint).
- **R2:** Confirm presigned upload → `confirm` verification → `download-url` → `delete` removes both DB row and R2 object.
- **Gemini:** Run `POST /api/v1/workspaces/{id}/ai/probe` as workspace `OWNER`, then evaluate `rag_min_similarity_score` on sample workspace documents.
