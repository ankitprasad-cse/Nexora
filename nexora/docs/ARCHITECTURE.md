# Nexora Architecture Specification

**Your Knowledge. Beyond Limits.**

Nexora is an AI-powered personal and collaborative knowledge management platform engineered as a multi-tenant, citation-grounded full-stack application.

## 1. Locked Technology Stack

| Layer | Technology | Rationale |
| :--- | :--- | :--- |
| Frontend | React 19, Vite, TypeScript, Tailwind CSS v4, React Router, Axios | Fast SPA build, strict typing against Pydantic schemas, clean styling |
| Backend | Python 3.12+, FastAPI, Pydantic v2, SQLAlchemy 2, Alembic | Clear async/sync REST API, automatic OpenAPI docs, strong Python AI ecosystem |
| Database | Neon PostgreSQL + `pgvector` | Serverless Postgres with native branching and HNSW cosine similarity search |
| Auth | Clerk (`@clerk/clerk-react` + `clerk-backend-api`) | Managed RS256 JWKS auth, MFA, session rotation; zero DIY password storage |
| Object Storage | Cloudflare R2 (via `boto3` S3v4) | S3-compatible private bucket with zero egress fees and presigned URLs |
| AI / Embeddings | Google Gemini API (`google-genai` SDK) | `gemini-helium` (default), `gemini-4-neon` (optional complex), `gemini-embedding-2` (1536 dims) |

## 2. Six Final Engineering Safeguards

1. **Verified Gemini Model IDs Only**: Zero deprecated models (`gemini-1.5-*`, `gemini-2.0-*`, `gemini-pro`). All model IDs live in backend environment variables (`GEMINI_GENERATION_MODEL`, `GEMINI_COMPLEX_MODEL`, `GEMINI_EMBEDDING_MODEL`).
2. **Durable PostgreSQL-Backed Job Recovery & Lease Fencing**: All document ingestion attempts persist state in `document_processing_jobs` with `max_attempts`, `source_sha256`, `lease_token`, monotonic `lease_generation`, `lease_expires_at`, and `next_retry_at`. FastAPI `BackgroundTasks` provides low-latency dispatch after commit, while a `lifespan`-managed PostgreSQL recovery sweeper (`SELECT ... FOR UPDATE SKIP LOCKED`) reclaims pending and expired-lease jobs across restarts without requiring Redis or Celery. Workers renew leases via a heartbeat daemon and abort uncommitted writes immediately on lease loss or source SHA-256 drift.
3. **Mandatory Workspace-Level Authorization**: Every protected endpoint verifies both Clerk JWT identity **and** active membership + role (`OWNER`, `EDITOR`, `VIEWER`) in `workspace_members` before querying Postgres, R2, or `pgvector`. Automated negative tests verify zero cross-user / cross-workspace leakage.
4. **Strict Sequential 17-Phase Implementation**: Each phase is implemented, tested, and validated before proceeding to the next.
5. **Preserved Target Architecture**: FastAPI is never silently replaced with Node.js inside AI Studio.
6. **Zero Mock-as-Real Policy**: Disconnected or unimplemented backend services surface honest status messages—never fabricated data presented as live.

## 3. Repository Structure

- `/` — React + Vite + TypeScript frontend (`src/lib/`, `src/types/`, `src/components/`, `src/pages/`)
- `/backend/` — Python FastAPI backend (`app/`, `alembic/`, `tests/`, `requirements.txt`, `pyproject.toml`, `.env.example`, `README.md`)
- `/docs/` — Architecture, deployment, rollback, and M6 verification documentation

## 4. Database Schema (23 Tables — UUID PKs + UTC Timestamps)

**Core (12 tables):**
1. `users` — Maps unique `clerk_user_id` (`sub` claim) to email, display name, avatar, nullable `clerk_updated_at`
2. `workspaces` — `type` (`private` | `shared`), `owner_id`
3. `workspace_members` — Unique `(workspace_id, user_id)`, `role` (`owner` | `editor` | `viewer`)
4. `invitations` — Hashed opaque token, email, role, expiration, accepted timestamp
5. `collections` — Scoped to `workspace_id`
6. `documents` — `r2_object_key`, `upload_status`, `storage_verified`, `sha256_checksum`, `indexed_sha256`, `uploaded_at`, `processing_status`, `graph_status`, `graph_indexed_sha256`, `graph_extracted_at`, `graph_last_error`, mime type, size, uploader (migrations `20261218_0003`, `20261218_0004`, `20261218_0005`)
7. `document_chunks` — Denormalized `workspace_id`, composite FK `(workspace_id, document_id) -> documents(workspace_id, id)`, unique `(workspace_id, document_id, id)`, text, `content_sha256`, `page_or_slide_number`, heading path, `embedding vector(1536)` with HNSW `vector_cosine_ops` index, `tsvector` for hybrid keyword search
8. `tags` — Unique per `workspace_id`
9. `document_tags` — Join table between `documents` and `tags`
10. `conversations` — `mode` (`knowledge` | `general`), optional document/collection scope
11. `messages` — Role, content, `insufficient_evidence` boolean flag
12. `message_sources` — Citation snapshot linking assistant replies to `document_chunks`

**Advanced, Operational & Reliability (11 tables):**
13. `knowledge_nodes` — `concept` | `topic` | `document` | `person` | `organization` | `technology` | `location` | `other`, canonical `normalized_label`, nullable `description`, partial unique entity index (`WHERE type <> 'document'`) and anchor index (`WHERE type = 'document'`) (migration `20261218_0005`)
14. `knowledge_edges` — Directed/weighted relationships with composite workspace FKs, `provenance_status` (`verified` | `legacy_unverified`), nullable `confidence` (Noisy-OR for `verified`, `NULL` for `legacy_unverified`) (migration `20261218_0005`)
15. `knowledge_node_mentions` — Chunk-level provenance linking entities to `document_chunks(workspace_id, document_id, id)` with `excerpt`, `excerpt_type`, `confidence`, `source_sha256` (migration `20261218_0005`)
16. `knowledge_edge_evidence` — Chunk-level evidence linking edges to `document_chunks(workspace_id, document_id, id)` with `excerpt`, `excerpt_type`, `confidence`, `source_sha256` (migration `20261218_0005`)
17. `activity_logs` — Audit trail for workspace invites, uploads, role changes, deletes, graph extraction/invalidation
18. `document_processing_jobs` — Persistent ingestion status, `attempt_count`, `max_attempts`, `source_sha256`, fenced lease columns (`lease_owner`, `lease_token`, `lease_generation`, `lease_expires_at`), `next_retry_at`, `warnings_json`, `last_error`, recovery index, and partial unique active-job constraint (migration `20261218_0004`)
19. `webhook_events` — Atomic deduplication ledger (`UNIQUE (provider, event_id)`, `event_type`, nullable `event_occurred_at`, `received_at`) added in migration `20261218_0002`
20. `pending_storage_deletions` — Durable Cloudflare R2 orphan-deletion outbox with fenced leases and `ON DELETE SET NULL` workspace attribution (migration `20261222_0006`)
21. `rate_limit_admissions` — Single admission row per accepted HTTP request preventing dual-key Tier B1 global double-counting (migration `20261222_0006`)
22. `rate_limit_key_hits` — Per-scope HMAC-SHA-256 hit rows linked via composite `(admission_id, tier)` FK with `ON DELETE CASCADE` (migration `20261222_0006`)
23. `rate_limit_tier_state` — Per-tier sweep watermarks seeded for `A`, `B1`, `B2`, `C`, `D` (migration `20261222_0006`)

## 5. REST API Contract (`/api/v1`)

- **System**: `GET /health`, `GET /health/live`, `GET /health/ready` (DB `SELECT 1` + config presence flags only)
- **User / Auth**: `GET /users/me`, `PATCH /users/me`, `POST /webhooks/clerk`
- **Workspaces**: `GET/POST /workspaces`, `GET/PATCH/DELETE /workspaces/{id}`, `POST /workspaces/{id}/invite`, `POST /invitations/accept`, `GET /workspaces/{id}/members`, `PATCH/DELETE /workspaces/{id}/members/{user_id}`
- **Documents**: `POST /workspaces/{workspace_id}/documents/upload-url`, `POST /workspaces/{workspace_id}/documents/{id}/confirm`, `GET /workspaces/{workspace_id}/documents/{id}/status`, `POST /workspaces/{workspace_id}/documents/{id}/retry`, `GET /workspaces/{workspace_id}/documents`, `GET/PATCH/DELETE /workspaces/{workspace_id}/documents/{id}`, `GET /workspaces/{workspace_id}/documents/{id}/download-url`, `POST /workspaces/{workspace_id}/documents/{id}/retry-upload`, `POST /workspaces/{workspace_id}/documents/cleanup-stale`
- **Collections**: `GET/POST /workspaces/{workspace_id}/collections`, `GET/PATCH/DELETE /workspaces/{workspace_id}/collections/{collection_id}`
- **AI (Phases 9, 11, 12 & 14 implemented)**: `GET /ai/status`, `POST /workspaces/{workspace_id}/ai/probe` (`OWNER` only; per-process cooldown), `POST /workspaces/{workspace_id}/chat` (`mode: "knowledge"` → grounded RAG `KnowledgeChatService`; `mode: "general"` → isolated zero-retrieval `GeneralChatService`), `GET /workspaces/{workspace_id}/chat/history` (optional `?mode=knowledge|general`), `GET/DELETE /workspaces/{workspace_id}/chat/{conversation_id}`, `POST /workspaces/{workspace_id}/ai/summarize/{document_id}`, `POST /workspaces/{workspace_id}/ai/generate-quiz/{document_id}`, `POST /workspaces/{workspace_id}/ai/compare` (explicit opt-in `use_complex_model` for `gemini-4-neon`, zero silent fallback)
- **Search & Graph (Phases 10, 13 & 15 implemented)**: `GET /workspaces/{workspace_id}/tags`, `POST /workspaces/{workspace_id}/search/semantic`, `POST /workspaces/{workspace_id}/search/hybrid` (RRF `k=60`), `GET /workspaces/{workspace_id}/search/keyword`, `GET /workspaces/{workspace_id}/knowledge-graph`, `GET /workspaces/{workspace_id}/knowledge-graph/documents`, `GET /workspaces/{workspace_id}/knowledge-graph/nodes/{node_id}`, `GET /workspaces/{workspace_id}/knowledge-graph/edges/{edge_id}`, `POST /workspaces/{workspace_id}/knowledge-graph/documents/{document_id}/extract` (`EDITOR+`)

## 6. 17-Phase Implementation Checklist

- [x] **Phase 1**: Requirements, architecture validation, and environment decisions
- [x] **Phase 2**: Repository scaffolding, environment templates, and frontend foundation
- [x] **Phase 3**: Frontend interface, design system, and 10-page navigation shell
- [x] **Phase 4**: FastAPI backend foundation (`/api/v1`, config, CORS, error handling, `/health`)
- [x] **Phase 5**: Neon PostgreSQL schema (16 tables), `pgvector(1536)`, HNSW index, Alembic migrations
- [x] **Phase 6**: Clerk JWT auth, user sync, private/shared workspaces, RBAC & isolation tests
- [x] **Phase 7**: Document upload validation & Cloudflare R2 presigned URLs
- [x] **Phase 8**: Parsing & ingestion pipeline (PDF, DOCX, PPTX, TXT, Markdown) + durable PostgreSQL recovery sweeper, fenced leases & retries
- [x] **Phase 9**: Google Gemini integration (`gemini-helium`, `gemini-embedding-2` @ 1536 dims) — Interactions API (`google-genai>=2.34.0,<3.0.0`), explicit opt-in `gemini-4-neon`, authenticated status & `OWNER` probe, zero migration (`20261218_0004` stays head)
- [x] **Phase 10**: `pgvector` retrieval, workspace filtering, hybrid keyword + vector search (RRF `k=60`), and workspace-scoped Collections CRUD (zero migration; `20261218_0004` stays head)
- [x] **Phase 11**: Knowledge-based AI chat with citations, excerpts & insufficient-evidence guardrail (optimistic concurrency `409 CONVERSATION_MODIFIED_RETRY`, history/evidence separation, honest `excerpt_type`, zero migration; `20261218_0004` stays head)
- [x] **Phase 12**: Isolated General AI chat (zero document retrieval, zero embeddings, separate `GeneralChatService`, `422` scope rejection, cross-mode `409 CONVERSATION_MODE_MISMATCH`, optimistic concurrency, zero migration; `20261218_0004` stays head)
- [x] **Phase 13**: Smart Search UI & endpoints (semantic, keyword, hybrid, workspace/collection/document/format/tag filters, read-only `GET /workspaces/{workspace_id}/tags`, honest relevance provenance, pagination, retry, zero migration; `20261218_0004` stays head)
- [x] **Phase 14**: AI Summarization, Quiz Generator & Multi-Document Comparison (workspace-scoped `/workspaces/{workspace_id}/ai/*`, bounded even sampling, fair comparison budget allocation, exact per-document provenance, interactive quiz-taking UI, zero migration; `20261218_0004` stays head)
- [x] **Phase 15**: Knowledge Graph extraction, storage & interactive visualization (migration `20261218_0005`, composite workspace/document/chunk FKs, `knowledge_node_mentions` & `knowledge_edge_evidence`, deterministic Noisy-OR confidence & diminishing-return weight aggregation, `legacy_unverified` lifecycle, 7-step atomic cleanup, `workspace -> document -> job` lock order, interactive SVG canvas)
- [x] **Phase 16**: Automated pytest suite, security & cross-workspace audit, rate limiting & consistency hardening (implemented; runtime verification tracked in Stage 3/5/7)
- [ ] **Phase 17**: Staging readiness verification (M1–M5 implemented; M6/final `READY FOR STAGING` verification in progress)
