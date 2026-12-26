# Nexora Phase 9 Implementation Plan (Final Revised) — Google Gemini Integration (`gemini-helium`, `gemini-embedding-2` @ 1536 dims)

> **Exact Phase 9 Title (Locked Architecture Spec):** *Google Gemini integration (`gemini-helium`, `gemini-embedding-2` @ 1536 dims)*
> *(Note: the root README currently summarizes Phase 9 as "Google Gemini Generation Integration & Prompt Pipelines"; the authoritative title and scope come from the approved 17-phase architecture checklist.)*

This revised plan finalizes Nexora's unified, server-side **Google Gemini foundation**—connecting the `google-genai` Interactions API for text, structured JSON, and streaming generation alongside `gemini-embedding-2` query and document embeddings at 1,536 dimensions—while preserving every approved decision, safeguard, and migration from Phases 1–8.

---

## User Review & Critical Decisions

> [!IMPORTANT] All four architectural decisions and all five final revision safeguards are locked below.

- **Confirmed Decision 1 — SDK Surface:** Standardize on the **Interactions API** (`client.interactions.create`) for text, structured JSON, and streaming generation, and retain `client.models.embed_content` exclusively for `gemini-embedding-2` (1,536-dim MRL-truncated, L2-normalized vectors).
- **Confirmed Decision 2 — Complex Model (`gemini-4-neon`):** Support `gemini-4-neon` strictly as an **explicit opt-in** choice. Never infer availability from config presence or a passing `gemini-helium` probe; report it as **configured, unverified** until its own explicit probe succeeds. Never silently fall back.
- **Confirmed Decision 3 — Database Migrations:** **No migration in Phase 9 (no migration `0005`).** Keep `20261218_0004` as the single Alembic head and leave migrations `0001`–`0004` completely untouched.
- **Confirmed Decision 4 — Readiness Endpoints:** Expose both a **read-only authenticated AI status endpoint** (`GET /api/v1/ai/status`) and an **opt-in authenticated live connectivity probe** (`POST /api/v1/workspaces/{workspace_id}/ai/probe`).

> [!WARNING] **Final Revision Corrections Incorporated:**
> 1. **Pinned Gemini 4 SDK Baseline:** Raise `google-genai` to **`>=2.34.0,<3.0.0`** (the verified Gemini 4-compatible Python baseline with Interactions API, automatic continuation support, and `v1beta` default stability while avoiding accidental major-version `3.x` breaking changes). Note that `2.34.0+` drops Python 3.10, which aligns cleanly with Nexora's Python 3.12+ target. Retain the runtime `hasattr(client, "interactions")` check failing honestly with `GEMINI_SDK_OUTDATED`.
> 2. **Strict `gemini-4-neon` Entitlement Honesty:** Report Neon strictly as `configured_unverified` (never inferred available from key config or a passing Helium probe). Distinguish billing/paid-tier, enterprise eligibility, regional restriction, permission, and auth failures cleanly—with zero silent fallback.
> 3. **Honest Probe Cooldown Scope:** No shared rate-limiter backend (Redis/distributed store) exists today (`slowapi` is listed in requirements but not wired to shared storage). The Phase 9 cooldown is explicitly **per-process (single-worker)** only—**not** a deployment-wide rate limit across multiple workers or replicas. Shared rate limiting remains scoped to Phase 16.
> 4. **Real Pinned-SDK Compatibility Verification:** Fake-client tests alone are insufficient. Phase 9 includes a dedicated local **pinned-SDK contract test suite** verifying actual `google-genai` Interactions API parameter casing (`snake_case`), model-specific `thinking_level` acceptance, `response_format` structured JSON schema rules, streaming `step.delta` event parsing, and `output_text` response extraction against the installed SDK signatures (plus opt-in live smoke tests when real keys are supplied).
> 5. **Deterministic HTTP Status Codes:** `GEMINI_PAID_MODEL_REQUIRED` always returns **`HTTP 402 Payment Required`**—one deterministic status, never `402 or 502`.

---

## 1. Overview, Objectives, Scope & Deliverables

- **What Phase 9 Delivers:** A shared, strongly typed, server-side Gemini integration layer inside FastAPI that every future intelligence phase (Phases 10–15) builds on—covering client initialization, query embeddings, text/JSON/streaming generation via Interactions API, strict model allowlisting, unified deterministic error classification, bounded transient retries, and honest readiness/probe diagnostics.
- **Explicit Objectives:**
  1. Unify Gemini configuration, timeout enforcement, SDK version/capability checks, and `google-genai` client lifecycle behind one server-side core module.
  2. Extend `gemini-embedding-2` support from **document-only** (Phase 8) to **query embeddings** (`task_type="RETRIEVAL_QUERY"`) so Phase 10 `pgvector` retrieval plugs directly in.
  3. Implement reusable **Interactions API** helpers (`generate_text`, `generate_json`, `stream_text`) using `snake_case` parameters and defaulting to `store=False`.
  4. Enforce explicit model selection (`gemini-helium` default; `gemini-4-neon` explicit opt-in only, unverified until explicitly probed) and block deprecated models (`gemini-1.5-*`, `gemini-2.0-*`, `gemini-pro`).
  5. Add honest authenticated AI status and `OWNER`-gated live connectivity probing, surfaced cleanly inside the existing Settings Security & Runtime Status tab.
- **Dependencies:**
  - Builds directly on **Phase 4** (FastAPI config, exception envelopes, `/health/ready`), **Phase 5** (`vector(1536)` schema & HNSW index), **Phase 6** (Clerk JWT verification & workspace RBAC), **Phase 7** (verified R2 documents), and **Phase 8** (`document_chunks` & `GeminiEmbeddingService` with `RETRIEVAL_DOCUMENT`).
  - **External dependency:** Valid server-side `GEMINI_API_KEY` (paid tier / eligible account / supported region required only when explicitly probing or invoking `gemini-4-neon`).
- **Explicit Out of Scope (Reserved for Phases 10–16):**
  - `pgvector` cosine similarity search, keyword/hybrid search, or workspace chunk retrieval (**Phase 10**).
  - Citation-grounded Knowledge Chat and insufficient-evidence guardrails (**Phase 11**).
  - Isolated General AI Chat and conversation persistence (**Phase 12**).
  - Smart Search UI & endpoints (**Phase 13**).
  - Summarization, Quiz Generation, and Multi-Document Comparison endpoints/UI (**Phase 14**).
  - Knowledge Graph extraction & visualization (**Phase 15**).
  - Deployment-wide / distributed rate limiting (**Phase 16**).
  - Persistent AI usage/token-cost tables (no migration `0005` in Phase 9).

---

## 2. Repository Audit — Already Built vs. Still Needed

### Already Implemented (Phases 1–8 — Preserved Untouched)
- **Settings & Safeguard #1:** Typed Pydantic settings already define `GEMINI_API_KEY` (`SecretStr`), `GEMINI_GENERATION_MODEL` (`gemini-helium`), `GEMINI_COMPLEX_MODEL` (`gemini-4-neon`), `GEMINI_EMBEDDING_MODEL` (`gemini-embedding-2`), `EMBEDDING_DIMENSIONS` (`1536`), placeholder detection, and deprecated-model rejection.
- **Health Readiness:** `GET /api/v1/health/ready` already reports `gemini_api: "configured" | "unconfigured"` honestly without claiming live connectivity.
- **Document Embeddings (Phase 8):** `GeminiEmbeddingService` already implements batched `gemini-embedding-2` calls (`task_type="RETRIEVAL_DOCUMENT"`), 1,536-dim validation, finiteness/zero-vector checks, L2 unit normalization, timeout configuration, `LeaseLostError` abort hooks, and `GEMINI_UNCONFIGURED` fast-fail.
- **Frontend Status Shell & Error Handling:** The Settings Security & Runtime Status tab already displays live FastAPI/DB/Clerk health using Nexora's established theme tokens (`--nx-bg`, `--nx-surface`, `--nx-border`, `--nx-accent`, `--nx-text`), and shared API helpers normalize `{ code, message, detail, request_id }`.
- **Rate Limiting Status Confirmed:** `slowapi` appears only as a dependency requirement; **no** shared rate-limiter store (Redis/distributed cache) is currently configured in the backend.

### Still Needed in Phase 9
- **SDK Baseline Pin:** Update backend dependency constraint from `google-genai>=1.0.0` to **`google-genai>=2.34.0,<3.0.0`**.
- **Shared Gemini Core Module:** Client factory, `SecretStr` guard, `interactions` capability check (`GEMINI_SDK_OUTDATED`), installed SDK version inspection, unified deterministic error classifier (preserving Phase 8 `IngestionError` semantics), and bounded exponential-backoff retry helper.
- **Query Embedding Method:** Add `embed_query(text)` to `GeminiEmbeddingService` (`task_type="RETRIEVAL_QUERY"`, non-empty/length validation, identical 1,536-dim L2 unit normalization).
- **Generation Service (Interactions API):** New `GeminiGenerationService` wrapping `client.interactions.create` with:
  - `generate_text(...)`
  - `generate_json(..., schema=...)` using `response_format={"type": "text", "mime_type": "application/json", "schema": ...}`
  - `stream_text(...)` consuming `step.delta` events where `delta.type == "text"`
  - Strict model-tier resolution (`"default"` → `gemini-helium`, `"complex"` → `gemini-4-neon`, explicit opt-in only, zero silent fallback)
  - `store=False` privacy default
  - Per-model `thinking_level` validation (lowercase literals; `"minimal"` allowed on `gemini-helium`, rejected on `gemini-4-neon`; `thinking_budget` and deprecated `temperature`/`top_p`/`top_k` omitted)
  - Safe `output_text` property reading (handling `None` on thought/tool-only turns without calling `output_text()`)
  - Bounded exponential backoff retry **only** for transient errors (`429`, `500`, `502`, `503`, `504`, network timeout), never retrying billing/entitlement/regional/auth/validation errors
- **Authenticated Status & Probe Endpoints:** New `/ai` router with `GET /api/v1/ai/status` and `POST /api/v1/workspaces/{workspace_id}/ai/probe` (`OwnerAccessDep` + clearly documented per-process cooldown guard).
- **Docs & Outdated UI Note Cleanup:** Align root README Phase 9 title with the architecture spec, and update the outdated Settings note that still describes `BackgroundTasks` as non-durable (now backed by Phase 8's PostgreSQL recovery sweeper).
- **Minimal Settings UI Panel:** Add the **Gemini AI Integration** status & optional `OWNER` live probe card inside **Settings → Security & Runtime Status** (zero API key input fields).

---

## 3. User Experience & Visual Design (Minimal Settings Surface)

- **Key User Flow:**
  1. Authenticated user opens **Settings → Security & Runtime Status**.
  2. Nexora calls `GET /api/v1/ai/status` and renders honest, non-billing posture:
     - API key configuration state (`Configured` vs. `Unconfigured`)
     - Installed `google-genai` SDK version & Interactions API capability status
     - Default model (`gemini-helium`) — *unverified until probed*
     - Complex model (`gemini-4-neon`) — explicitly labeled **`Configured · unverified (opt-in only)`** (never inferred available from key config or a Helium pass!)
     - Embedding model (`gemini-embedding-2` · `1,536 dims`)
     - Privacy posture (`Stateless · store: false`)
     - Probe protection note (`Per-process cooldown only — not deployment-wide`)
  3. An active workspace `OWNER` may click **Run live probe** (with checkbox *Include explicit `gemini-4-neon` probe*, **unchecked by default**) to verify live connectivity for:
     - `gemini-helium` minimal text round-trip
     - `gemini-embedding-2` single-query 1,536-dim vector verification
     - `gemini-4-neon` minimal text round-trip *(only when explicitly checked)*
  4. Each check displays its own independent outcome (`Verified`, `Failed`, or `Skipped`), latency (`tabular-nums` ms), verified vector dimension (for embeddings), and deterministic error code—so a passing Helium check **never** turns Neon green.
- **Visual Identity & Consistency:** Reuses Nexora's existing Settings tokens verbatim (`--nx-bg`, `--nx-surface`, `--nx-border`, `--nx-accent`, `--nx-success`, `--nx-warning`, `--nx-danger`, mono technical identifiers, `tabular-nums` latencies). Zero new pages, zero API key inputs, zero fabricated green states.
- **Interactive Feedback:** Disabled probe button during flight, spinner state, explicit cooldown notice on HTTP `429`, non-blocking inline error banners displaying sanitized error code + `request_id`.

---

## 4. Technical Architecture & Data Strategy

### System Diagram

```text
┌──────────────────────────────┐        HTTPS + Clerk Bearer JWT        ┌────────────────────────────────────┐
│  React + Vite Frontend       │ ────────────────────────────────────▶  │  FastAPI Backend (/api/v1)         │
│  Settings → Security Tab     │                                        │                                    │
│  • Read-only AI status card  │ ◀────────────────────────────────────  │  GET  /ai/status (Auth required)   │
│  • Neon: unverified until    │     Honest JSON (no keys/secrets)      │  POST /workspaces/{id}/ai/probe    │
│    explicitly probed         │                                        │   (OWNER + per-process cooldown)   │
│  • OWNER live probe control  │                                        └─────────────────┬──────────────────┘
└──────────────────────────────┘                                                          │
                                                               ┌──────────────────────────┴───────────────────────────┐
                                                               ▼                                                      ▼
                                                ┌─────────────────────────────┐                       ┌───────────────────────────────┐
                                                │  GeminiGenerationService    │                       │  GeminiEmbeddingService       │
                                                │  • Interactions API         │                       │  • models.embed_content       │
                                                │    client.interactions      │                       │    (gemini-embedding-2)       │
                                                │    .create(store=False)     │                       │  • RETRIEVAL_DOCUMENT (Ph 8)  │
                                                │  • snake_case params        │                       │  • RETRIEVAL_QUERY    (Ph 9)  │
                                                │  • text / JSON / stream     │                       │  • 1,536-dim + L2 normalize   │
                                                │  • gemini-helium (default)  │                       └──────────────┬────────────────┘
                                                │  • gemini-4-neon (opt-in,   │                                      │
                                                │    never inferred/fallback) │                                      │
                                                └──────────────┬──────────────┘                                      │
                                                               │                                                     │
                                                               └──────────────────────┬──────────────────────────────┘
                                                                                      ▼
                                                                       ┌──────────────────────────────┐
                                                                       │  Shared Gemini Core Helper   │
                                                                       │  • SecretStr key guard       │
                                                                       │  • SDK >=2.34.0,<3.0.0 check │
                                                                       │  • HTTP timeout bounds       │
                                                                       │  • Deterministic error map   │
                                                                       │  • Transient retry / backoff │
                                                                       └──────────────┬───────────────┘
                                                                                      ▼
                                                                       ┌──────────────────────────────┐
                                                                       │  Google Gemini API           │
                                                                       │  (server-side GEMINI_API_KEY)│
                                                                       └──────────────────────────────┘
```

### Database Changes & Migration Strategy
- **Zero database schema changes and zero new migrations (no migration `0005`).**
- Alembic head remains **`20261218_0004`**.
- `documents`, `document_chunks` (`vector(1536)` + HNSW `vector_cosine_ops`), and `document_processing_jobs` remain untouched.

### API Endpoints & Authorization Matrix

| Method & Path | Access Control | External Calls | Purpose & Behavior |
| :--- | :--- | :--- | :--- |
| `GET /api/v1/health/ready` *(existing)* | Public | None | Unchanged minimal readiness check (`gemini_api: configured \| unconfigured`). |
| `GET /api/v1/ai/status` *(new)* | Authenticated Clerk user (`CurrentUserDep`) | **None** | Returns honest config state, model IDs, `complex_model_status: "configured_unverified" \| "unconfigured"`, `embedding_dimensions`, `sdk_version`, `sdk_supports_interactions`, `store_default: false`, `complex_model_policy: "explicit_opt_in"`, and `probe_rate_limit_scope: "per_process"`. Never infers Neon availability or leaks secrets. |
| `POST /api/v1/workspaces/{workspace_id}/ai/probe` *(new)* | Workspace **`OWNER`** only (`OwnerAccessDep`) + **per-process** cooldown | Live Gemini API (tiny probe) | Opt-in probe accepting `{ include_complex_model: bool = false, include_embedding: bool = true }` (`extra="forbid"`). Runs independent checks for Helium, Embedding, and (only if checked) Neon. Returns per-target `status` (`verified` \| `failed` \| `skipped`), latency, verified dim, and deterministic sanitized error code. |

### Deterministic Error Handling Taxonomy

All upstream Gemini failures normalize to Nexora's `{ code, message, detail, request_id }` envelope with **one deterministic HTTP status per error code** (zero ambiguous alternatives, zero leaked keys or raw tracebacks):

| Error Code | HTTP Status (Deterministic) | Retryable | Trigger Condition |
| :--- | :--- | :--- | :--- |
| `GEMINI_UNCONFIGURED` | `503` | No | Missing or placeholder `GEMINI_API_KEY`. |
| `GEMINI_SDK_OUTDATED` | `503` | No | Installed `google-genai` lacks `client.interactions` or required Interactions API surface. |
| `GEMINI_PAID_MODEL_REQUIRED` | **`402`** | No | Billing / paid-tier entitlement required (e.g., `gemini-4-neon` on a free-tier key). |
| `GEMINI_ENTITLEMENT_REQUIRED` | `403` | No | Account / enterprise eligibility or allowlist restriction on the requested model. |
| `GEMINI_REGION_RESTRICTED` | `403` | No | Model or feature unavailable in the caller/project's geographic region. |
| `GEMINI_AUTH_FAILED` | `502` | No | Upstream `401` / `403` / `API_KEY_INVALID` / generic `PERMISSION_DENIED` (kept `502` so frontend never confuses upstream key errors with Clerk session `401`/`WORKSPACE_FORBIDDEN` `403`). |
| `GEMINI_MODEL_NOT_FOUND` | `502` | No | Upstream `404 NOT_FOUND` on configured model ID. |
| `GEMINI_RATE_LIMITED` | `429` | Yes (bounded) | Upstream `429 RESOURCE_EXHAUSTED` after bounded retries, or per-process probe cooldown hit. |
| `GEMINI_TRANSIENT_ERROR` | `503` | Yes (bounded) | Upstream `500`/`502`/`503`/`504`, timeout, or connection reset after bounded retries. |
| `GEMINI_INVALID_OUTPUT` | `502` | No | Empty `output_text`, malformed JSON response, missing `step.delta` text, or unexpected embedding shape/NaN/zero vector. |

---

## 5. Step-by-Step Implementation Plan

1. **Dependencies & Configuration Updates:**
   - Update backend dependency floor from `google-genai>=1.0.0` to **`google-genai>=2.34.0,<3.0.0`** (explicitly preserving `v1beta` default behavior and Python 3.12+ compatibility).
   - Add typed Gemini generation settings (HTTP timeout, max retries, retry base delay, default `thinking_level`, per-process probe cooldown seconds, max query chars) with strict validators rejecting deprecated models and invalid `thinking_level` values. Mirror defaults in `.env.example`.
2. **Shared Gemini Core Module:**
   - Extract `SecretStr` configuration guard, client factory (`http_options={"timeout": ...}`), installed SDK version + `interactions` capability detection, deterministic error classifier (separating billing `402`, enterprise eligibility `403`, regional restriction `403`, upstream auth `502`, rate-limit `429`, transient `503`), and bounded exponential-backoff retry helper—keeping Phase 8 `IngestionError` mapping backward-compatible.
3. **Extend Embedding Service with Query Embeddings:**
   - Refactor `GeminiEmbeddingService` to use the shared core module while keeping Phase 8's `embed_documents` contract and `LeaseLostError` abort semantics untouched.
   - Add `embed_query(text)` using `task_type="RETRIEVAL_QUERY"`, strict non-empty & length validation, and 1,536-dim L2 unit normalization.
4. **Implement `GeminiGenerationService` (Interactions API):**
   - Resolve model tiers strictly (`"default"` → `gemini-helium`, `"complex"` → `gemini-4-neon`, explicit opt-in only, zero fallback).
   - Implement `generate_text`, `generate_json` (lowercase JSON Schema in `response_format`), and `stream_text` (yielding text deltas from `step.delta` events where `event.delta.type == "text"`).
   - Use exact Python SDK `snake_case` parameters (`model`, `input`, `system_instruction`, `generation_config`, `response_format`, `store`, `stream`), default `store=False`, omit `thinking_budget` and deprecated `temperature`/`top_p`/`top_k`, validate `thinking_level` per model, and read `output_text` strictly as a property.
   - Enforce input length limits and include untrusted-context delimiting helpers ready for Phase 11 RAG prompts.
5. **Add Authenticated API Schemas, Dependencies & Endpoints:**
   - Define strict Pydantic schemas (`extra="forbid"`) for AI status (`complex_model_status: "configured_unverified" | "unconfigured"`, `probe_rate_limit_scope: "per_process"`) and live probe results (never exposing secrets or raw upstream exceptions).
   - Add a simple thread-safe **per-process** probe cooldown tracker (explicitly documented as single-worker only, not global/deployment-wide).
   - Wire `GET /api/v1/ai/status` and `POST /api/v1/workspaces/{workspace_id}/ai/probe` (`OwnerAccessDep`) into `/api/v1` with clean DI overrides for testing.
6. **Frontend Integration (Settings → Security Tab):**
   - Add TypeScript types and client methods for `aiApi.getStatus()` and `aiApi.probe(workspaceId, payload)`.
   - Add the **Gemini AI Integration** status & opt-in `OWNER` live probe panel (explicitly showing `gemini-4-neon` as `Configured · unverified` until its own probe succeeds, noting per-process cooldown scope, zero API key inputs).
   - Update the outdated Settings note about `BackgroundTasks` non-durability to accurately reflect Phase 8's PostgreSQL recovery sweeper.
7. **Comprehensive Tests (Unit + API/RBAC + Pinned-SDK Contract Suite) & Docs:**
   - **Unit tests:** Model allowlist & deprecated rejection, `thinking_level` compatibility per model, `store=False` default, deterministic error classifier (`402` billing vs. `403` enterprise/regional vs. `502` auth vs. `429` vs. `503`), retry backoff boundaries, `embed_query` (`RETRIEVAL_QUERY`, 1,536-dim L2 norm), `generate_text`/`generate_json`/`stream_text`, and zero silent Neon fallback.
   - **API & RBAC tests:** `GET /api/v1/ai/status` (`401` anonymous, `200` signed in, Neon reported `configured_unverified`, `probe_rate_limit_scope == "per_process"`, zero secrets leaked); `POST .../ai/probe` (`OWNER` only, `VIEWER`/`EDITOR`/outsider → `403`, extra fields → `422`, cooldown → `429`, `GEMINI_UNCONFIGURED` → `503`, `GEMINI_PAID_MODEL_REQUIRED` → `402`, independent Helium vs. Neon results).
   - **Pinned-SDK Contract Tests (local `backend/.venv`, real installed `google-genai>=2.34.0,<3.0.0`):** Validate actual `client.interactions.create` inspectable signature & `snake_case` parameter acceptance (`model`, `input`, `system_instruction`, `generation_config`, `response_format`, `store`, `stream`), model-specific `thinking_level` validation, structured JSON payload shape, streaming event schema (`step.delta` + `delta.type == "text"`), and `output_text` property extraction—not solely mocked fake clients.
   - **Docs alignment:** Update architecture checklist, backend README, and root README Phase 9 title/status, clearly noting the per-process cooldown limit and zero migration `0005`.
8. **Verification & Honest Reporting:**
   - Run frontend build + `tsc --noEmit`, Python `compileall` + AST/lint compliance (`<=100` chars, zero `B009`, valid imports, migration head still `20261218_0004`), and pure-stdlib behavioral checks, strictly separating container checks from local Windows pinned-SDK and live-service checks.

---

## 6. Testing & Verification Boundaries

| Check / Test Suite | Runnable in This Container? | Requires Local Windows `backend/.venv` / Live Keys? |
| :--- | :--- | :--- |
| Frontend Vite build & `tsc --noEmit` | **Yes** | — |
| Python `compileall`, syntax, E501 (`<=100`), `B009`, import & migration-head (`0004`) checks | **Yes** | — |
| Pure-stdlib behavioral tests (model allowlist, `thinking_level` rules, deterministic `402`/`403`/`502`/`429`/`503` error classification, backoff math, L2 query vector normalization, JSON validation, no-secret schema checks) | **Yes** | — |
| Full `pytest`, `ruff`, FastAPI `TestClient` RBAC & per-process cooldown tests | No (no `pip`/`pytest`/`fastapi` in container) | **Yes** — local Windows `backend/.venv` |
| **Pinned `google-genai>=2.34.0,<3.0.0` SDK contract tests** (real signature/parameter casing, `thinking_level`, `response_format`, `step.delta`, `output_text` extraction) | No (SDK not installed in container) | **Yes** — local Windows `backend/.venv` with `pip install -r requirements.txt` |
| Live `gemini-helium` + `gemini-embedding-2` (1,536 dims) probe | No | **Yes** — valid `GEMINI_API_KEY` |
| Live `gemini-4-neon` explicit opt-in probe (verifying billing/enterprise/regional access) | No | **Yes** — paid/eligible `GEMINI_API_KEY` in supported region |
| End-to-end Clerk JWT + Neon + R2 + Gemini flow | No | **Yes** — full `.env.local` & `backend/.env` |

---

## 7. Architectural & Security Risks and Safeguards

| Risk | Safeguard in Phase 9 |
| :--- | :--- |
| **SDK mismatch / missing Interactions API features** | Pin `google-genai>=2.34.0,<3.0.0` (verified Gemini 4 baseline preserving `v1beta` defaults), verify real signatures via pinned-SDK contract tests, and keep runtime `hasattr(client, "interactions")` returning `GEMINI_SDK_OUTDATED`. |
| **False confidence in `gemini-4-neon` availability** | Report `gemini-4-neon` strictly as `configured_unverified` until its own explicit probe succeeds; distinguish `402` billing, `403` enterprise eligibility, `403` regional restriction, and `502` auth errors; never auto-fall back to `gemini-helium`. |
| **Overstating probe rate limiting in multi-worker deploys** | Gate probe behind `OwnerAccessDep`, keep prompt tokens minimal and Neon unchecked by default, enforce a thread-safe **per-process** cooldown, and explicitly document/expose `probe_rate_limit_scope: "per_process"` until Phase 16 adds shared/distributed rate limiting. |
| **Wrong Interactions API casing or deprecated params** | Lock `snake_case` params (`model`, `input`, `system_instruction`, `generation_config`, `response_format`, `store`, `stream`), omit `temperature`/`top_p`/`top_k`/`thinking_budget`, validate `thinking_level` per model, and validate against the real pinned SDK in `backend/.venv`. |
| **Ambiguous upstream error HTTP status codes** | Enforce one deterministic HTTP code per error code (e.g., `GEMINI_PAID_MODEL_REQUIRED` → always `402`, upstream auth → `502`, never conflating with Clerk `401` or `WORKSPACE_FORBIDDEN` `403`). |
| **Cross-user data retention via Gemini server storage** | Pass `store=False` on all Phase 9 calls. Future stateful phases (Phases 11–12) must never trust a client-supplied `previous_interaction_id` without server-side ownership binding. |
| **Embedding space drift between indexed chunks & queries** | Share identical `gemini-embedding-2`, `output_dimensionality=1536`, and L2 unit normalization across Phase 8 `RETRIEVAL_DOCUMENT` and Phase 9 `RETRIEVAL_QUERY`. |
| **Secret or raw prompt leakage** | Keep `GEMINI_API_KEY` inside `SecretStr`, zero API key inputs in UI, sanitize upstream error text, and never log keys or raw user prompts. |
| **Prompt injection in upcoming RAG phases** | Keep privileged instructions strictly in top-level `system_instruction`, enforce input caps, and provide untrusted-context delimiting helpers for Phase 11. |

---

## Ready for Final Approval

All five final corrections are incorporated. No application files or migrations have been modified, and no migration `0005` will be created. Approve this revised plan to begin Phase 9 implementation.
