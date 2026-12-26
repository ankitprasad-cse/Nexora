# Nexora Rollback, Dead-Letter & Operator CLI Runbook

Scope: Safe rollback procedures, migration `0006` downgrade safeguards, R2 deletion outbox dead-letter recovery (`python -m app.cli.outbox`), HMAC secret rotation, CI audit exceptions, and offline/live RAG calibration (`python -m app.cli.rag_eval`).

> **Privacy & security rule:** Never print raw R2 `object_key` values, secret keys, JWTs, or cross-workspace document/chunk UUIDs in logs, tickets, or reports.

---

## 1. Safe Rollback Order

1. **Rollback frontend first** if the regression is UI-only (redeploy previous pinned frontend image; `index.html` uses `no-cache` so clients pick it up immediately).
2. **Rollback backend application image** to the previous pinned digest while keeping schema at `0006` whenever possible (`0006` is additive and safe with prior code).
3. **Only downgrade migration `0006` as a last resort** after completing Section 2 so zero pending R2 orphan deletions are silently lost.
4. **Re-run smoke checks** (`/healthz`, `/api/v1/health/live`, `/api/v1/health/ready`) and verify logs show clean startup and shutdown.

---

## 2. Migration `0006` Downgrade Guard (`pending_storage_deletions`)

Downgrading from `0006` drops the durable outbox and distributed rate-limit tables. **Never run `alembic downgrade` blindly.**

1. **Inspect `failed_terminal` rows first** (from `backend/`, inside container or operator shell with DB access):
   ```bash
   python -m app.cli.outbox inspect --limit 100 --json
   ```
   *(Outputs safe metadata only: `id`, `object_key_sha256`, `reason`, `attempts`, `lease_generation`, `last_error_code`, timestamps — never raw `object_key`.)*
2. **Check total pending/leasing/completed/failed_terminal counts** via read-only SQL (status values enforced by DB `CHECK` constraint):
   ```sql
   SELECT status, COUNT(*) AS row_count
   FROM pending_storage_deletions
   GROUP BY status
   ORDER BY status;
   ```
3. **Export a safe audit snapshot** (store in encrypted operator storage; delete after resolution):
   - Export `id`, `workspace_id`, `document_id`, `object_key_sha256`, `reason`, `status`, `attempts`, `last_error_code`, `created_at`, `updated_at` **only** if a rollback requires dropping the table.
4. **Drain or resolve rows** (`requeue` / `acknowledge` — see Section 3) until `pending`, `leasing`, and `failed_terminal` counts are `0` or explicitly accepted and documented by the incident owner.
5. **Confirm Neon backup exists**, then execute downgrade only with explicit approval:
   ```bash
   alembic downgrade 20261218_0005
   ```

---

## 3. R2 Deletion Outbox Dead-Letter CLI (`app.cli.outbox`)

No public HTTP endpoint exists for outbox administration. Run from `backend/`:

```bash
# List failed_terminal rows safely (text or JSON)
python -m app.cli.outbox inspect --limit 50 --offset 0
python -m app.cli.outbox inspect --limit 50 --offset 0 --json

# Requeue a single failed_terminal record back to pending (after fixing R2 outage/IAM issue)
python -m app.cli.outbox requeue <outbox-uuid>

# Acknowledge a single failed_terminal record as completed (only after verifying object is already gone in R2)
python -m app.cli.outbox acknowledge <outbox-uuid>
```

Operational notes:
- Requeue and acknowledge operate strictly on `failed_terminal` records and require explicit operator UUID input.
- If `inspect` reports `last_error_code` indicating permission or endpoint misconfiguration, fix R2 credentials/policy first before bulk-requeuing.
- Confirm row resolution by re-running `inspect` and checking outbox sweeper logs.

---

## 4. `RATE_LIMIT_HMAC_SECRET` Rotation Timeline (Bounded Dual-Key Overlap)

Nexora supports zero-reset rolling rotation using `RATE_LIMIT_HMAC_SECRET_PREVIOUS` and optional `RATE_LIMIT_HMAC_PREVIOUS_EXPIRES_AT` (timezone-aware ISO-8601 UTC timestamp). New admissions always sign with `RATE_LIMIT_HMAC_SECRET` and `RATE_LIMIT_HMAC_KEY_VERSION`, while the previous secret is accepted strictly during an overlap window bounded by `max_rate_limit_window_seconds` (default `300s`, the largest configured tier window — `Settings` rejects overlaps longer than this cap and rejects identical current/previous secrets or `key_version < 2`).

1. **T - 15 min:** Generate a fresh `>= 32`-byte (256-bit) cryptographically random secret in your secret manager. Do **not** paste it in chat or tickets.
2. **T - 0 min (Overlap Deploy):** Update all replicas together in the secret store:
   - Set `RATE_LIMIT_HMAC_SECRET` to the **new** secret (must differ from the previous secret).
   - Increment `RATE_LIMIT_HMAC_KEY_VERSION` (must be **`>= 2`**, e.g. `1` -> `2`).
   - Set `RATE_LIMIT_HMAC_SECRET_PREVIOUS` to the **old** secret.
   - Optionally set `RATE_LIMIT_HMAC_PREVIOUS_EXPIRES_AT` to a timezone-aware UTC timestamp at most `max_rate_limit_window_seconds` ahead (if omitted, each process defaults to `now + max_rate_limit_window_seconds`).
3. **T + 0–5 min:** Perform a rolling restart of all backend replicas (graceful shutdown `35s / 15s / 10s`). Replicas continue matching in-flight prior-version keys during the bounded overlap window without doubling effective rate limits.
4. **T + `max_rate_limit_window_seconds` (+ buffer):** Verify all replicas run on the new `key_version` and the overlap window has elapsed.
5. **Cleanup Deploy:** Unset both `RATE_LIMIT_HMAC_SECRET_PREVIOUS` and `RATE_LIMIT_HMAC_PREVIOUS_EXPIRES_AT` (`RATE_LIMIT_HMAC_PREVIOUS_EXPIRES_AT` cannot remain set without `RATE_LIMIT_HMAC_SECRET_PREVIOUS`), then roll replicas. Old-version rows are pruned automatically via `rate_limit_prune_interval_seconds`.
6. **T + 24 h:** Retire the previous secret version in the secret manager after confirming zero rollback need.

---

## 5. CI Dependency Audit Policy & Exception Tracking (`<= 30 days`)

Blocking audits run in separate CI workflows:
- **Backend (`.github/workflows/backend-ci.yml`):** `pip-audit -r requirements.txt --strict --ignore-vuln CVE-2026-137940` (blocking on any unignored vulnerability; dev/CI tools live in `backend/requirements-dev.txt`; `pip-audit` is installed in the CI runner only).
- **Frontend (`.github/workflows/frontend-ci.yml`):** `bun audit --audit-level=high` against committed `bun.lock` (blocking on `high` and `critical`; `low`/`moderate` logged for triage).

Temporary ignores (`--ignore-vuln <PYSEC/GHSA/CVE>` or `--ignore=<GHSA>`) are allowed **only** with a PR review comment **and** a row below expiring in **`<= 30 days`**:

| Stack | Advisory ID | Package & Version | Severity | Why Unaffected / Compensating Control | Owner | Approved Date (UTC) | Expiry Date (UTC, `<= 30d`) |
|---|---|---|---|---|---|---|---|
| Backend | `CVE-2026-137940` (`GHSA-rr9w-vmjp-9cg9`) | `pillow==13.0.0` (transitive via `python-pptx==1.0.2`) | High (DoS / `SIGFPE`) | No upstream fix released (`13.0.0` is latest on PyPI). Zero direct `PIL` imports in `backend/app/`; `import pptx` does not load `PIL.ImageMath`; `_extract_pptx()` reads text frames, tables, and speaker notes only; standalone TIFF uploads are disallowed (`.pdf/.docx/.pptx/.txt/.md` allowlist + OOXML/ZIP-bomb caps + `25 MB` / `300`-slide limits); non-root `USER 10001:10001`, `read_only: true`, `no-new-privileges`, `cap_drop: ALL`. Re-check PyPI before expiry. | Ankit Prasad (Project Owner) | `2026-12-25` | `2027-01-24T00:00:00Z` |
| _Example: Frontend_ | _GHSA-yyyy-yyyy-yyyy_ | _pkg@x.y.z_ | _high_ | _Build-time devDep only; not bundled in `dist/`_ | _@owner_ | _YYYY-MM-DD_ | _YYYY-MM-DD_ |

Expired exceptions must be fixed, upgraded in a dedicated reviewed PR, or escalated before merge.

---

## 6. RAG Similarity-Threshold Calibration CLI (`app.cli.rag_eval`)

`rag_min_similarity_score` defaults to `0.35` and **must not** be changed without reproducible M4 evidence.

### Offline Evaluation (No DB / No Gemini Calls)
Run from `backend/`:
```bash
python -m app.cli.rag_eval validate --dataset docs/rag_calibration_dataset.example.json

python -m app.cli.rag_eval evaluate \
  --dataset docs/rag_calibration_dataset.example.json \
  --snapshots docs/rag_candidate_snapshots.example.json \
  --mode hybrid \
  --format both \
  --thresholds 0.25,0.30,0.35,0.40,0.45,0.50 \
  --output-json /tmp/rag_eval_report.json \
  --output-md /tmp/rag_eval_report.md
```

### Live Read-Only Evaluation (Staging / Approved Neon Workspace Only)
```bash
python -m app.cli.rag_eval evaluate \
  --dataset /path/to/labelled_dataset.json \
  --workspace-id <workspace-uuid> \
  --mode hybrid \
  --format both \
  --thresholds 0.25,0.30,0.35,0.40,0.45,0.50 \
  --output-json /tmp/rag_eval_live.json \
  --output-md /tmp/rag_eval_live.md
```

Safety invariants:
- Live mode is strictly read-only (zero INSERT/UPDATE/DELETE/migrations).
- Reports emit missing expected chunk/document **counts** only — never raw UUID lists or cross-workspace existence signals.
- Keep `dataset_sha256`, `snapshots_sha256`, UTC `created_at`, `embedding_dimensions`, and `candidate_pool_size` attached to any threshold-change PR.
