# Security Summary

**Reviewed Files**: 14 (backend auth, config, logging, webhooks, repositories, services, tests, and frontend Clerk bridge/API client)
**Issues Resolved**: 7

### Issues Resolved
| Area | File | Line | What Was Happening | Impact | Status | How It Was Fixed |
|---|---|---|---|---|---|---|
| Webhook Database Usage | `backend/app/api/v1/endpoints/webhooks.py` | 21 | A database session was opened before verifying the Svix webhook signature. | Medium | Fixed | Signature verification on the raw request body now runs first; database sessions open only after verification passes. |
| Clerk Client Caching & Claims | `backend/app/core/security.py` | 81 | A new Clerk SDK client was created on every request, and optional issuer/audience/PEM key checks and staging/production authorized-party checks were missing. | High | Fixed | Reuses a cached Clerk client keyed by secret fingerprint, validates `authorized_parties` against wildcards, fails closed if empty in staging/production, and passes optional `audience`, `jwt_key`, and `issuer` checks. |
| Cookie Cross-Origin Protection | `backend/app/core/security.py` | 67 | State-changing requests authenticating via `__session` cookie without a Bearer header lacked an explicit `Origin` allowlist check. | Medium | Fixed | Added an `Origin` check against `CLERK_AUTHORIZED_PARTIES` for cookie-only `POST`, `PUT`, `PATCH`, and `DELETE` requests. |
| Co-Owner & Last-Owner Races | `backend/app/services/workspace_service.py` | 162 | Concurrent owner role changes or removals were not row-locked, and removing/demoting the primary `owner_id` left `workspaces.owner_id` stale. | High | Fixed | Added row-level locking (`with_for_update`) on workspace and owner rows, protected the last remaining owner, and automatically reassigned `workspaces.owner_id` to a remaining owner when a co-owner leaves or is demoted. |
| Invitation Concurrency & Reuse | `backend/app/services/workspace_service.py` | 275 | Re-inviting the same email left earlier pending tokens valid, concurrent accepts were unlocked, and an existing member accepting an invite could see the invited role in the response. | Medium | Fixed | Revokes prior pending invites for the same workspace/email, locks the invitation row on acceptance (`with_for_update`), and returns the member's effective existing role. |
| Webhook Duplicate & Conflict Handling | `backend/app/services/auth_service.py` | 106 | Concurrent duplicate `user.created` events or email conflicts could raise unhandled database integrity errors, and `whsec_` secrets lacked log redaction. | Medium | Fixed | Added rollback + re-read idempotency on integrity conflicts (returning `duplicate_ignored` / `ignored_email_conflict`), kept deactivated users inactive, and added `whsec_` secret redaction to structured logs. |
| Auth Test Envelope Mismatch | `backend/tests/test_security_and_tokens.py` | 235 | Protected-route tests asserted `response.json()["error"]["code"]`, which did not match FastAPI's flat `{code, message, detail, request_id}` error envelope. | Low | Fixed | Updated assertions to match the real flat error contract and added tests for issuer mismatch, wildcard/empty `azp`, cookie origin rejection, client caching, log redaction, co-owner transfer, and superseded invite revocation. |

### Safeguards Verified
| Area | File | How It's Protected |
|---|---|---|
| Browser Token Storage | `src/lib/api.ts`, `src/components/auth/ClerkAuthBridge.tsx` | Clerk session tokens are fetched dynamically into memory per request and never written to `localStorage` or `sessionStorage`. |
| Dependency Security | `bun.lock` | `bun audit` checked 277 frontend packages and found 0 known vulnerabilities. |
| Invitation Token Hashing | `backend/app/core/security.py` | Opaque 256-bit random tokens (`secrets.token_urlsafe(32)`) are stored solely as SHA-256 hex digests and verified with constant-time `hmac.compare_digest`. |
| Tenant & Role Isolation | `backend/app/api/deps.py`, `backend/app/repositories/identity.py` | All `/workspaces/{workspace_id}*` routes verify Clerk JWT first (before opening a DB session) and enforce `workspace_members` membership and role (`OWNER`/`EDITOR`/`VIEWER`) server-side. |
| Mass-Assignment Protection | `backend/app/schemas/identity.py` | All Phase 6 request schemas enforce `extra="forbid"`, omit `owner_id`/`user_id`/`is_active`, and limit invitations to `EDITOR` or `VIEWER` (mirrored by DB CHECK constraint `role <> 'owner'`). |
| Frontend Safe Rendering | `src/` | Zero `dangerouslySetInnerHTML` or `innerHTML` usage found across frontend source files. |

### Needs Follow-Up (External / Local Runtime)
- **Live Clerk runtime checks** (`clerk-backend-api` RS256 signature validation, `AuthenticateRequestOptions` kwargs, JWKS fetching and key rotation, and real `svix` signature/timestamp verification) require real Clerk credentials inside your local Windows `backend/.venv`.
- **Persistent cross-instance webhook deduplication**: The approved Phase 5 16-table schema does not include a separate `webhook_events` table, so duplicate suppression across restarts currently relies on Svix's ±5-minute timestamp tolerance plus unique `clerk_user_id` constraints and integrity-conflict handling.

## PoC Verification

### 1. Unauthenticated / Forged Webhook Flooding
| Field | Value |
|---|---|
| Issue Type | Database resource consumption before webhook signature verification |
| Impact | Medium |
| Affected File | `backend/app/api/v1/endpoints/webhooks.py:24` |
| Test Scenario | `POST /api/v1/webhooks/clerk` with raw body `{"type":"user.created"}` and missing or invalid Svix headers |

#### Step-by-Step Trace
| Step | What Happens in the Code | Outcome |
|---|---|---|
| 1 | Request enters `clerk_webhook(request, settings)` with no DB dependency injected. | No DB connection acquired |
| 2 | Reads raw bytes via `await request.body()` and passes them to `verify_clerk_webhook_payload(...)`. | Unparsed raw body verified |
| 3 | Unconfigured secret raises `503 CLERK_WEBHOOK_UNCONFIGURED`; missing headers raise `401 WEBHOOK_HEADERS_MISSING`; bad signature raises `401 WEBHOOK_SIGNATURE_INVALID`. | **Handled Safely** |

**Fix Verified** — Invalid or unauthenticated webhook requests never reach `get_session_factory(settings)` or Neon PostgreSQL.

### 2. Concurrent Last-Owner Demotion / Stale `owner_id`
| Field | Value |
|---|---|
| Issue Type | Race condition on last-owner check and stale ownership reference |
| Impact | High |
| Affected File | `backend/app/services/workspace_service.py:162` |
| Test Scenario | Two co-owners attempt to demote/remove each other simultaneously, or primary `owner_id` is demoted while another `OWNER` remains |

#### Step-by-Step Trace
| Step | What Happens in the Code | Outcome |
|---|---|---|
| 1 | `get_by_id_for_update(workspace_id)` locks the workspace row inside the transaction. | Concurrent requests serialize |
| 2 | `list_owners_for_update(workspace_id)` locks all current `OWNER` rows. | Accurate locked count |
| 3 | If `len(owners) <= 1`, raises `409 LAST_OWNER_PROTECTED`; otherwise, if `target_user_id == workspace.owner_id`, reassigns `workspace.owner_id` to a remaining owner before commit. | **Handled Safely** |

**Fix Verified** — Workspaces cannot lose their final owner or end up with a stale `owner_id`.

### 3. Reused / Superseded / Concurrent Invitation Acceptance
| Field | Value |
|---|---|
| Issue Type | Replay or concurrent redemption of workspace invitations |
| Impact | Medium |
| Affected File | `backend/app/services/workspace_service.py:275` |
| Test Scenario | Re-inviting an email and attempting to redeem the old token, or submitting two concurrent accepts for one valid token |

#### Step-by-Step Trace
| Step | What Happens in the Code | Outcome |
|---|---|---|
| 1 | `create_invitation` revokes all prior pending unaccepted invites for `(workspace_id, email)`. | Old token returns `410 INVITATION_REVOKED` |
| 2 | `accept_invitation` locks the matching row via `get_by_token_hash_for_update(token_hash)` and re-checks digest via `hmac.compare_digest`. | Concurrent requests serialize |
| 3 | Checks `revoked_at`, `accepted_at` (`409 INVITATION_USED`), `expires_at` (`410 INVITATION_EXPIRED`), and verified email match (`403`), and preserves existing higher role. | **Handled Safely** |

**Fix Verified** — Each invitation token can be redeemed at most once by its matching verified email before expiry.

### 4. Untrusted Cookie Mutation & Untrusted JWT Issuer / Empty `azp`
| Field | Value |
|---|---|
| Issue Type | Cross-origin cookie mutation, untrusted issuer acceptance, or missing `azp` in production |
| Impact | High |
| Affected File | `backend/app/core/security.py:67` |
| Test Scenario | Cookie-only `POST` with `Origin: https://evil.example`, JWT with unexpected `iss`, or `app_env=production` with empty `CLERK_AUTHORIZED_PARTIES` |

#### Step-by-Step Trace
| Step | What Happens in the Code | Outcome |
|---|---|---|
| 1 | Cookie-only unsafe methods run `_enforce_cookie_origin_check`, rejecting missing or unlisted `Origin`. | `401 AUTH_ORIGIN_FORBIDDEN` |
| 2 | Empty `CLERK_AUTHORIZED_PARTIES` in `staging`/`production` fails closed before SDK call. | `503 CLERK_AZP_UNCONFIGURED` |
| 3 | When `CLERK_ISSUER` is configured, mismatched `iss` claim raises before returning identity. | `401 AUTH_ISSUER_INVALID` |

**Fix Verified** — Cookie mutations, untrusted issuers, and misconfigured production `azp` lists are rejected server-side.
