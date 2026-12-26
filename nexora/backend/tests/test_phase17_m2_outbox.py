"""Phase 17 M2 tests: durable R2 orphan-deletion outbox, fencing, CLI, and lifecycle."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError

from app.cli.outbox import run_cli, serialize_terminal_row
from app.core.config import Settings
from app.core.exceptions import ServiceUnavailableError
from app.models.enums import (
    DocumentFormat,
    DocumentUploadStatus,
    ProcessingStatus,
    WorkspaceRole,
    WorkspaceType,
)
from app.models.identity import User, Workspace
from app.models.knowledge import Document
from app.repositories.outbox import OutboxRepository
from app.services.document_service import DocumentService
from app.services.outbox_worker import (
    compute_retry_backoff_seconds,
    execute_claimed_deletion,
    run_outbox_sweeper,
    sanitize_error_code,
)
from app.services.storage_deletion import hash_object_key


class _FakeOutboxStore:
    """In-memory store simulating PostgreSQL row state and partial unique active-key index."""

    def __init__(self) -> None:
        self.rows: dict[uuid.UUID, SimpleNamespace] = {}
        self.locked_ids: set[uuid.UUID] = set()
        self.fail_on_commit = False
        self.commits = 0
        self.rollbacks = 0


class _FakeOutboxSession:
    """Minimal session stub implementing outbox queries, fences, and savepoints."""

    def __init__(
        self,
        store: _FakeOutboxStore,
        *,
        worker_lock_set: set[uuid.UUID] | None = None,
    ) -> None:
        self.store = store
        self._worker_lock_set = worker_lock_set
        self._snapshot: dict[uuid.UUID, dict[str, Any]] | None = None
        self._in_savepoint = False

    def _begin_tx_snapshot(self) -> None:
        if self._snapshot is None:
            self._snapshot = {rid: dict(vars(r)) for rid, r in self.store.rows.items()}

    def begin_nested(self) -> Any:
        # Simulate savepoint semantics for active-key IntegrityError recovery.
        pre = {rid: dict(vars(r)) for rid, r in self.store.rows.items()}
        session = self

        class _Savepoint:
            def __enter__(self) -> None:
                session._in_savepoint = True

            def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
                session._in_savepoint = False
                if exc_type is not None:
                    session.store.rows = {rid: SimpleNamespace(**vals) for rid, vals in pre.items()}

        return _Savepoint()

    def execute(self, stmt: Any) -> Any:
        compiled = (
            stmt.compile(dialect=postgresql.dialect())
            if getattr(stmt, "__module__", "").startswith("sqlalchemy.dialects.postgresql")
            else stmt.compile()
        )
        sql = str(compiled).lower()
        params = compiled.params
        self._begin_tx_snapshot()

        if sql.startswith("insert into pending_storage_deletions"):
            key_sha256 = params["object_key_sha256"]
            has_active = any(
                r.object_key_sha256 == key_sha256 and r.status in ("pending", "leasing")
                for r in self.store.rows.values()
            )
            inserted_id = None if has_active else params["id"]
            if inserted_id is not None:
                self.store.rows[inserted_id] = SimpleNamespace(
                    id=inserted_id,
                    workspace_id=params.get("workspace_id"),
                    document_id=params.get("document_id"),
                    object_key=params["object_key"],
                    object_key_sha256=key_sha256,
                    reason=params["reason"],
                    status=params["status"],
                    attempts=params["attempts"],
                    max_attempts=params["max_attempts"],
                    next_attempt_at=params["next_attempt_at"],
                    lease_token=params.get("lease_token"),
                    lease_generation=params["lease_generation"],
                    lease_expires_at=params.get("lease_expires_at"),
                    last_error_code=params.get("last_error_code"),
                    created_at=params["created_at"],
                    updated_at=params["updated_at"],
                    completed_at=params.get("completed_at"),
                )

            class _InsertRes:
                def scalar_one_or_none(self) -> Any:
                    return inserted_id

            return _InsertRes()

        if (
            sql.startswith("select")
            and "pending_storage_deletions.id" in sql
            and "limit" in sql
            and "object_key_sha256 =" in sql
        ):
            # Used by requeue_terminal active-conflict pre-check or prune subquery.
            sha = params.get("object_key_sha256_1")
            exclude_id = params.get("id_1")
            match = next(
                (
                    r.id
                    for r in self.store.rows.values()
                    if r.object_key_sha256 == sha
                    and r.status in ("pending", "leasing")
                    and r.id != exclude_id
                ),
                None,
            )

            class _ConflictRes:
                def scalar_one_or_none(self) -> Any:
                    return match

            return _ConflictRes()

        if sql.startswith("select"):
            skip_locked = "skip locked" in sql
            if "id =" in sql and "status =" in sql:
                target_id = params.get("id_1")
                now = params.get("next_attempt_at_1") or params.get("lease_expires_at_1")
                row = self.store.rows.get(target_id) if target_id else None
                eligible = False
                if row is not None and now is not None:
                    eligible = (row.status == "pending" and row.next_attempt_at <= now) or (
                        row.status == "leasing" and row.lease_expires_at <= now
                    )
                if eligible and skip_locked and row is not None:
                    if row.id in self.store.locked_ids:
                        row = None
                    else:
                        self.store.locked_ids.add(row.id)
                        if self._worker_lock_set is not None:
                            self._worker_lock_set.add(row.id)
                elif not eligible:
                    row = None

                class _OneRes:
                    def scalar_one_or_none(self) -> Any:
                        return row

                return _OneRes()

            if "where pending_storage_deletions.id =" in sql:
                row = self.store.rows.get(params.get("id_1"))

                class _ByIdRes:
                    def scalar_one_or_none(self) -> Any:
                        return row

                return _ByIdRes()

            if (
                "failed_terminal" in str(params.values())
                or params.get("status_1") == "failed_terminal"
            ):
                rows = [r for r in self.store.rows.values() if r.status == "failed_terminal"]
                rows.sort(key=lambda r: (r.updated_at, r.created_at), reverse=True)
                offset = int(params.get("param_2") or 0)
                limit = int(params.get("param_1") or 50)
                sliced = rows[offset : offset + limit]

                class _Scalars:
                    def all(self) -> list[Any]:
                        return sliced

                class _TermRes:
                    def scalars(self) -> _Scalars:
                        return _Scalars()

                return _TermRes()

            # claim_batch query
            now = params.get("next_attempt_at_1") or params.get("lease_expires_at_1")
            limit = int(params.get("param_1") or 20)
            eligible_rows = [
                r
                for r in self.store.rows.values()
                if (r.status == "pending" and r.next_attempt_at <= now)
                or (r.status == "leasing" and r.lease_expires_at <= now)
            ]
            eligible_rows.sort(key=lambda r: (r.next_attempt_at, r.created_at))
            claimed: list[SimpleNamespace] = []
            for r in eligible_rows:
                if skip_locked and r.id in self.store.locked_ids:
                    continue
                if skip_locked:
                    self.store.locked_ids.add(r.id)
                    if self._worker_lock_set is not None:
                        self._worker_lock_set.add(r.id)
                claimed.append(r)
                if len(claimed) >= limit:
                    break

            class _BatchScalars:
                def all(self) -> list[Any]:
                    return claimed

            class _BatchRes:
                def scalars(self) -> _BatchScalars:
                    return _BatchScalars()

            return _BatchRes()

        if sql.startswith("update pending_storage_deletions"):
            target_id = params.get("id_1")
            row = self.store.rows.get(target_id) if target_id else None
            matched = (
                row is not None
                and row.status == params.get("status_1")
                and row.lease_token == params.get("lease_token_1")
                and row.lease_generation == params.get("lease_generation_1")
            )
            if matched and row is not None:
                for field in (
                    "status",
                    "attempts",
                    "next_attempt_at",
                    "lease_token",
                    "lease_expires_at",
                    "last_error_code",
                    "updated_at",
                    "completed_at",
                ):
                    if field in params:
                        setattr(row, field, params[field])

            class _UpdateRes:
                rowcount = 1 if matched else 0

            return _UpdateRes()

        if sql.startswith("delete from pending_storage_deletions"):
            cutoff = params.get("completed_at_1")
            batch_limit = int(params.get("param_1") or 500)
            to_delete = [
                r.id
                for r in sorted(
                    self.store.rows.values(),
                    key=lambda x: x.completed_at or datetime.max.replace(tzinfo=UTC),
                )
                if (
                    r.status == "completed"
                    and r.completed_at is not None
                    and r.completed_at <= cutoff
                )
            ][:batch_limit]
            for rid in to_delete:
                self.store.rows.pop(rid, None)

            class _DeleteRes:
                rowcount = len(to_delete)

            return _DeleteRes()

        raise AssertionError(f"Unhandled SQL in _FakeOutboxSession: {sql}")

    def flush(self) -> None:
        # Enforce partial unique active-key constraint during flush like PostgreSQL.
        active_keys: set[str] = set()
        for row in self.store.rows.values():
            if row.status in ("pending", "leasing"):
                if row.object_key_sha256 in active_keys:
                    raise IntegrityError("duplicate active key", {}, Exception("unique"))
                active_keys.add(row.object_key_sha256)

    def commit(self) -> None:
        if self.store.fail_on_commit:
            raise RuntimeError("Simulated commit failure")
        self.store.commits += 1
        self._release_locks()
        self._snapshot = None

    def rollback(self) -> None:
        self.store.rollbacks += 1
        if self._snapshot is not None:
            self.store.rows = {rid: SimpleNamespace(**vals) for rid, vals in self._snapshot.items()}
            self._snapshot = None
        self._release_locks()

    def close(self) -> None:
        self._release_locks()

    def refresh(self, obj: Any) -> None:
        del obj

    def _release_locks(self) -> None:
        if self._worker_lock_set is not None:
            for rid in list(self._worker_lock_set):
                self.store.locked_ids.discard(rid)
            self._worker_lock_set.clear()
        else:
            self.store.locked_ids.clear()


def _test_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "app_env": "test",
        "r2_outbox_enabled": True,
        "r2_outbox_poll_interval_seconds": 5,
        "r2_outbox_lease_seconds": 60,
        "r2_outbox_max_attempts": 3,
        "r2_outbox_batch_size": 10,
        "r2_outbox_completed_retention_days": 7,
        "r2_outbox_backoff_base_seconds": 15,
        "r2_outbox_backoff_max_seconds": 120,
        "r2_account_id": "acct",
        "r2_bucket_name": "bucket",
        "r2_access_key_id": SecretStr("ak"),
        "r2_secret_access_key": SecretStr("sk"),
    }
    defaults.update(overrides)
    return Settings(**defaults)


def test_backoff_bounds_and_error_code_sanitization() -> None:
    d1 = compute_retry_backoff_seconds(
        attempt=1, base_seconds=15, max_seconds=100, jitter_fn=lambda _: 0.0
    )
    d2 = compute_retry_backoff_seconds(
        attempt=2, base_seconds=15, max_seconds=100, jitter_fn=lambda _: 0.0
    )
    d5 = compute_retry_backoff_seconds(
        attempt=5, base_seconds=15, max_seconds=100, jitter_fn=lambda x: x
    )
    assert d1 == 15.0
    assert d2 == 30.0
    assert d5 == 100.0

    raw_err = ServiceUnavailableError("secret bucket path /ws/private/key.pdf leaked!")
    assert sanitize_error_code(raw_err) == "SERVICE_UNAVAILABLE"
    noisy = RuntimeError("token=abc123/secret?sig=xyz")
    assert sanitize_error_code(noisy) == "RuntimeError"


def test_disjoint_claims_lease_expiry_reclamation_and_stale_worker_fencing() -> None:
    store = _FakeOutboxStore()
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
    seed_session = _FakeOutboxSession(store)
    seed_repo = OutboxRepository(seed_session)  # type: ignore[arg-type]

    id1 = seed_repo.enqueue_object_deletion(
        workspace_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        object_key="ws/a/doc1.pdf",
        reason="document_deleted",
        max_attempts=3,
        now=now,
    )
    id2 = seed_repo.enqueue_object_deletion(
        workspace_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        object_key="ws/a/doc2.pdf",
        reason="document_deleted",
        max_attempts=3,
        now=now,
    )
    assert id1 is not None and id2 is not None
    # Duplicate active key is safely deduplicated without raising.
    dup = seed_repo.enqueue_object_deletion(
        workspace_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        object_key="ws/a/doc1.pdf",
        reason="document_deleted",
        max_attempts=3,
        now=now,
    )
    assert dup is None
    seed_session.commit()

    # Worker A holds row lock on first claimed row before commit; Worker B skips locked row.
    locks_a: set[uuid.UUID] = set()
    locks_b: set[uuid.UUID] = set()
    sess_a = _FakeOutboxSession(store, worker_lock_set=locks_a)
    sess_b = _FakeOutboxSession(store, worker_lock_set=locks_b)
    claims_a = OutboxRepository(sess_a).claim_batch(  # type: ignore[arg-type]
        batch_size=1, lease_seconds=60, now=now
    )
    claims_b = OutboxRepository(sess_b).claim_batch(  # type: ignore[arg-type]
        batch_size=1, lease_seconds=60, now=now
    )
    assert len(claims_a) == 1 and len(claims_b) == 1
    assert claims_a[0].id != claims_b[0].id
    assert claims_a[0].lease_token != claims_b[0].lease_token
    assert claims_a[0].lease_generation == 1
    sess_a.commit()
    sess_b.commit()

    stale_claim = claims_a[0]
    # After lease expires, Worker C reclaims the row with a new token and generation=2.
    later = now + timedelta(seconds=61)
    sess_c = _FakeOutboxSession(store)
    reclaimed = OutboxRepository(sess_c).claim_by_id(  # type: ignore[arg-type]
        outbox_id=stale_claim.id, lease_seconds=60, now=later
    )
    assert reclaimed is not None
    assert reclaimed.lease_token != stale_claim.lease_token
    assert reclaimed.lease_generation == 2
    sess_c.commit()

    # Stale Worker A cannot complete or fail the reclaimed job.
    sess_stale = _FakeOutboxSession(store)
    stale_repo = OutboxRepository(sess_stale)  # type: ignore[arg-type]
    assert stale_repo.mark_completed_fenced(stale_claim, now=later) is False
    assert (
        stale_repo.mark_failure_fenced(
            stale_claim,
            error_code="R2_UNAVAILABLE",
            retryable=True,
            retry_delay_seconds=15.0,
            now=later,
        )
        is None
    )
    sess_stale.commit()
    assert store.rows[stale_claim.id].status == "leasing"

    # Active Worker C completes successfully under the current fence.
    assert OutboxRepository(sess_c).mark_completed_fenced(reclaimed, now=later) is True
    sess_c.commit()
    assert store.rows[reclaimed.id].status == "completed"


def test_worker_retry_terminal_already_missing_and_no_raw_key_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = _FakeOutboxStore()
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
    secret_key = "ws/tenant-secret/private-doc-999.pdf"
    key_hash = hash_object_key(secret_key)
    seed_session = _FakeOutboxSession(store)
    outbox_id = OutboxRepository(seed_session).enqueue_object_deletion(  # type: ignore[arg-type]
        workspace_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        object_key=secret_key,
        reason="document_deleted",
        max_attempts=2,
        now=now,
    )
    assert outbox_id is not None
    seed_session.commit()

    def _open_repo() -> tuple[Any, OutboxRepository]:
        s = _FakeOutboxSession(store)
        return s, OutboxRepository(s)  # type: ignore[arg-type]

    # Attempt 1 fails transiently -> retried with backoff.
    s1, r1 = _open_repo()
    claim1 = r1.claim_by_id(outbox_id=outbox_id, lease_seconds=60, now=now)
    s1.commit()
    assert claim1 is not None
    with caplog.at_level(logging.WARNING, logger="nexora.storage.outbox"):
        res1 = execute_claimed_deletion(
            claim1,
            delete_fn=lambda _k: (_ for _ in ()).throw(
                ServiceUnavailableError(f"boom {secret_key}")
            ),
            outbox_repo_factory=_open_repo,
            backoff_base_seconds=15,
            backoff_max_seconds=300,
            clock=lambda: now,
            jitter_fn=lambda _: 0.0,
        )
    assert res1 == "retried"
    assert store.rows[outbox_id].status == "pending"
    assert store.rows[outbox_id].attempts == 1
    assert secret_key not in caplog.text
    assert key_hash in caplog.text

    # Attempt 2 hits max_attempts -> failed_terminal.
    after_backoff = now + timedelta(seconds=16)
    s2, r2 = _open_repo()
    claim2 = r2.claim_by_id(outbox_id=outbox_id, lease_seconds=60, now=after_backoff)
    s2.commit()
    assert claim2 is not None
    res2 = execute_claimed_deletion(
        claim2,
        delete_fn=lambda _k: (_ for _ in ()).throw(RuntimeError("network down")),
        outbox_repo_factory=_open_repo,
        backoff_base_seconds=15,
        backoff_max_seconds=300,
        clock=lambda: after_backoff,
        jitter_fn=lambda _: 0.0,
    )
    assert res2 == "failed_terminal"
    assert store.rows[outbox_id].status == "failed_terminal"

    # Separate key returning False (R2 404/NoSuchKey) completes as already_missing.
    s3, r3 = _open_repo()
    missing_id = r3.enqueue_object_deletion(
        workspace_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        object_key="ws/a/already-gone.pdf",
        reason="document_deleted",
        max_attempts=3,
        now=now,
    )
    assert missing_id is not None
    s3.commit()
    claim3 = r3.claim_by_id(outbox_id=missing_id, lease_seconds=60, now=now)
    s3.commit()
    assert claim3 is not None
    res3 = execute_claimed_deletion(
        claim3,
        delete_fn=lambda _k: False,
        outbox_repo_factory=_open_repo,
        backoff_base_seconds=15,
        backoff_max_seconds=300,
        clock=lambda: now,
    )
    assert res3 == "already_missing"
    assert store.rows[missing_id].status == "completed"


def test_cli_inspect_requeue_active_conflict_and_acknowledge() -> None:
    store = _FakeOutboxStore()
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
    secret_key = "ws/private/operator-check.pdf"
    key_sha = hash_object_key(secret_key)

    seed = _FakeOutboxSession(store)
    repo = OutboxRepository(seed)  # type: ignore[arg-type]
    term_id = repo.enqueue_object_deletion(
        workspace_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        object_key=secret_key,
        reason="document_deleted",
        max_attempts=1,
        now=now,
    )
    assert term_id is not None
    seed.commit()
    c = repo.claim_by_id(outbox_id=term_id, lease_seconds=60, now=now)
    assert c is not None
    repo.mark_failure_fenced(
        c, error_code="R2_UNAVAILABLE", retryable=False, retry_delay_seconds=1.0, now=now
    )
    seed.commit()

    def _opener() -> tuple[Any, OutboxRepository]:
        s = _FakeOutboxSession(store)
        return s, OutboxRepository(s)  # type: ignore[arg-type]

    # Inspect JSON never leaks raw object_key.
    out, err = io.StringIO(), io.StringIO()
    code = run_cli(["inspect", "--json"], open_repo=_opener, stdout=out, stderr=err)
    assert code == 0
    assert secret_key not in out.getvalue()
    parsed = json.loads(out.getvalue())
    assert len(parsed) == 1
    assert parsed[0]["object_key_sha256"] == key_sha
    assert "object_key" not in serialize_terminal_row(store.rows[term_id])

    # Active row for same key causes requeue active_conflict cleanly.
    s_act, r_act = _opener()
    active_id = r_act.enqueue_object_deletion(
        workspace_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        object_key=secret_key,
        reason="stale_upload_cleanup",
        max_attempts=3,
        now=now,
    )
    assert active_id is not None
    s_act.commit()
    out, err = io.StringIO(), io.StringIO()
    code = run_cli(["requeue", str(term_id)], open_repo=_opener, stdout=out, stderr=err)
    assert code == 1
    assert "active_conflict" in err.getvalue()
    assert secret_key not in err.getvalue()
    assert store.rows[term_id].status == "failed_terminal"

    # Once active row completes, requeue succeeds and preserves monotonic lease_generation.
    store.rows[active_id].status = "completed"
    store.rows[active_id].completed_at = now
    out, err = io.StringIO(), io.StringIO()
    code = run_cli(["requeue", str(term_id)], open_repo=_opener, stdout=out, stderr=err)
    assert code == 0
    assert store.rows[term_id].status == "pending"
    assert store.rows[term_id].lease_generation == 1

    # Re-escalate to terminal and verify explicit acknowledge.
    # run_cli(["requeue"]) stamps next_attempt_at with wall-clock UTC now().
    claim_now = datetime.now(UTC) + timedelta(seconds=5)
    s_ack, r_ack = _opener()
    c2 = r_ack.claim_by_id(outbox_id=term_id, lease_seconds=60, now=claim_now)
    assert c2 is not None
    assert c2.lease_generation == 2
    r_ack.mark_failure_fenced(
        c2,
        error_code="R2_UNAVAILABLE",
        retryable=False,
        retry_delay_seconds=1.0,
        now=claim_now,
    )
    s_ack.commit()
    out, err = io.StringIO(), io.StringIO()
    code = run_cli(["acknowledge", str(term_id)], open_repo=_opener, stdout=out, stderr=err)
    assert code == 0
    assert store.rows[term_id].status == "completed"
    assert store.rows[term_id].last_error_code == "operator_acknowledged"


def test_atomic_document_delete_rollback_skips_outbox_and_r2() -> None:
    store = _FakeOutboxStore()
    store.fail_on_commit = True
    session = _FakeOutboxSession(store)
    ws_id = uuid.uuid4()
    actor_id = uuid.uuid4()
    doc_id = uuid.uuid4()
    actor = User(id=actor_id, clerk_user_id="clerk_u", email="owner@example.com")
    doc = Document(
        id=doc_id,
        workspace_id=ws_id,
        uploaded_by=actor_id,
        title="Doc",
        original_filename="doc.txt",
        format=DocumentFormat.TXT,
        mime_type="text/plain",
        size_bytes=5,
        r2_object_key="ws/x/doc.txt",
        upload_status=DocumentUploadStatus.UPLOADED,
    )
    deleted_from_r2: list[str] = []

    class _FakeR2:
        def delete_object(self, key: str) -> bool:
            deleted_from_r2.append(key)
            return True

    svc = DocumentService(
        session=session,  # type: ignore[arg-type]
        r2_storage=_FakeR2(),  # type: ignore[arg-type]
        settings=_test_settings(),
    )
    svc.documents = SimpleNamespace(delete=lambda _d: None)  # type: ignore[assignment]
    svc.jobs = SimpleNamespace(get_active_for_document=lambda **_: None)  # type: ignore[assignment]
    svc.audit = SimpleNamespace(record=lambda **_: None)  # type: ignore[assignment]
    svc._require_document = lambda **_: doc  # type: ignore[method-assign]

    import app.services.document_service as doc_svc_mod

    orig_ws_repo = doc_svc_mod.WorkspaceRepository
    orig_cap = doc_svc_mod.capture_affected_edge_ids
    orig_clean = doc_svc_mod.run_post_provenance_cleanup
    try:
        doc_svc_mod.WorkspaceRepository = lambda _s: SimpleNamespace(  # type: ignore[assignment]
            get_by_id_for_update=lambda _id: Workspace(
                id=ws_id, name="WS", type=WorkspaceType.PRIVATE, owner_id=actor_id
            )
        )
        doc_svc_mod.capture_affected_edge_ids = lambda *_a, **_kw: []  # type: ignore[assignment]

        def _fake_cleanup(*_a: Any, **_kw: Any) -> SimpleNamespace:
            return SimpleNamespace(edges_removed=0, edges_recalculated=0, nodes_removed=0)

        doc_svc_mod.run_post_provenance_cleanup = _fake_cleanup  # type: ignore[assignment]
        with pytest.raises(RuntimeError, match="Simulated commit failure"):
            svc.delete_document(
                workspace_id=ws_id,
                document_id=doc_id,
                actor=actor,
                actor_role=WorkspaceRole.OWNER,
            )
    finally:
        doc_svc_mod.WorkspaceRepository = orig_ws_repo
        doc_svc_mod.capture_affected_edge_ids = orig_cap
        doc_svc_mod.run_post_provenance_cleanup = orig_clean

    assert store.rollbacks == 1
    assert store.rows == {}
    assert deleted_from_r2 == []


def test_requeue_terminal_recovers_from_concurrent_integrity_error() -> None:
    store = _FakeOutboxStore()
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
    sess = _FakeOutboxSession(store)
    repo = OutboxRepository(sess)  # type: ignore[arg-type]
    term_id = repo.enqueue_object_deletion(
        workspace_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        object_key="ws/race/doc.pdf",
        reason="document_deleted",
        max_attempts=1,
        now=now,
    )
    assert term_id is not None
    sess.commit()
    claim = repo.claim_by_id(outbox_id=term_id, lease_seconds=60, now=now)
    assert claim is not None
    repo.mark_failure_fenced(
        claim, error_code="R2_UNAVAILABLE", retryable=False, retry_delay_seconds=1.0, now=now
    )
    sess.commit()

    def _race_flush() -> None:
        raise IntegrityError("concurrent active key", {}, Exception("uq_active"))

    sess.flush = _race_flush  # type: ignore[method-assign]
    result = repo.requeue_terminal(outbox_id=term_id, now=now)
    assert result.status == "active_conflict"
    assert store.rows[term_id].status == "failed_terminal"


def test_sweeper_error_isolation_and_graceful_stop() -> None:
    calls = 0
    stop = asyncio.Event()

    class _FlakyWorker:
        def sweep_once(self) -> int:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("transient db blip")
            stop.set()
            return 1

    async def _run() -> None:
        settings = _test_settings(r2_outbox_poll_interval_seconds=5)
        worker_fn = lambda: _FlakyWorker()  # noqa: E731
        task = asyncio.create_task(
            run_outbox_sweeper(
                stop,
                settings,
                worker_factory=worker_fn,  # type: ignore[arg-type]
            )
        )
        await asyncio.sleep(0.05)
        stop.set()
        await asyncio.wait_for(task, timeout=2.0)

    asyncio.run(_run())
    assert calls >= 1


def test_migration_0006_unsafe_downgrade_override_logs_warning_without_raw_keys(
    caplog: pytest.LogCaptureFixture,
) -> None:
    path = (
        Path(__file__).resolve().parents[1]
        / "alembic"
        / "versions"
        / "20261222_0006_outbox_and_distributed_rate_limits.py"
    )
    spec = importlib.util.spec_from_file_location("mig_0006_test", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class _FakeConn:
        def execute(self, _stmt: Any) -> Any:
            return SimpleNamespace(all=lambda: [("failed_terminal", 2), ("pending", 3)])

    with pytest.raises(RuntimeError, match="unresolved rows remain"):
        mod._check_outbox_downgrade_safe(_FakeConn(), allow_override=False)

    with caplog.at_level(logging.WARNING, logger="alembic.migration.20261222_0006"):
        counts = mod._check_outbox_downgrade_safe(_FakeConn(), allow_override=True)
    assert counts == {"failed_terminal": 2, "pending": 3}
    assert "total=5" in caplog.text
    assert "failed_terminal=2" in caplog.text
    assert "pending=3" in caplog.text
    assert "object_key" not in caplog.text


def _make_retry_upload_fixture(
    *,
    old_key: str = "ws/tenant/documents/old-nonce.txt",
    fail_on_commit: bool = False,
    delete_impl: Any = None,
) -> tuple[_FakeOutboxStore, _FakeOutboxSession, DocumentService, Document, User, list[str]]:
    store = _FakeOutboxStore()
    store.fail_on_commit = fail_on_commit
    session = _FakeOutboxSession(store)
    now = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)
    ws_id = uuid.uuid4()
    actor_id = uuid.uuid4()
    doc_id = uuid.uuid4()
    actor = User(id=actor_id, clerk_user_id="clerk_retry", email="editor@example.com")
    doc = Document(
        id=doc_id,
        workspace_id=ws_id,
        uploaded_by=actor_id,
        title="Retry Doc",
        original_filename="retry.txt",
        format=DocumentFormat.TXT,
        mime_type="text/plain",
        size_bytes=42,
        r2_object_key=old_key,
        upload_status=DocumentUploadStatus.FAILED,
        storage_verified=False,
        processing_status=ProcessingStatus.PENDING,
        chunk_count=0,
        last_error="previous failure",
        created_at=now,
        updated_at=now,
    )
    deleted_keys: list[str] = []

    class _FakeR2:
        def ensure_configured(self) -> None:
            return None

        def generate_presigned_put_url(
            self,
            *,
            object_key: str,
            content_type: str,
            content_length: int,
            expires_in: int,
        ) -> str:
            del content_type, content_length, expires_in
            return f"https://example.r2.cloudflarestorage.com/{object_key}"

        def delete_object(self, key: str) -> bool:
            deleted_keys.append(key)
            if delete_impl is not None:
                return bool(delete_impl(key))
            return True

    svc = DocumentService(
        session=session,  # type: ignore[arg-type]
        r2_storage=_FakeR2(),  # type: ignore[arg-type]
        settings=_test_settings(),
    )
    svc.audit = SimpleNamespace(record=lambda **_: None)  # type: ignore[assignment]
    svc._require_document = lambda **_: doc  # type: ignore[method-assign]
    return store, session, svc, doc, actor, deleted_keys


def test_retry_upload_enqueues_old_key_only_and_completes_fast_path() -> None:
    old_key = "ws/tenant/documents/old-retry.txt"
    store, _session, svc, doc, actor, deleted_keys = _make_retry_upload_fixture(old_key=old_key)

    resp = svc.retry_upload(
        workspace_id=doc.workspace_id,
        document_id=doc.id,
        actor=actor,
    )

    new_key = doc.r2_object_key
    assert new_key != old_key
    assert resp.document.upload_status == DocumentUploadStatus.AWAITING_UPLOAD
    assert resp.required_headers == {"Content-Type": "text/plain"}
    assert new_key in resp.upload_url
    assert deleted_keys == [old_key]
    assert len(store.rows) == 1
    row = next(iter(store.rows.values()))
    assert row.object_key == old_key
    assert row.object_key != new_key
    assert row.reason == "upload_retry_superseded"
    assert row.status == "completed"


def test_retry_upload_commit_failure_rolls_back_outbox_and_skips_r2() -> None:
    old_key = "ws/tenant/documents/old-rollback.txt"
    store, _session, svc, doc, actor, deleted_keys = _make_retry_upload_fixture(
        old_key=old_key,
        fail_on_commit=True,
    )

    with pytest.raises(RuntimeError, match="Simulated commit failure"):
        svc.retry_upload(
            workspace_id=doc.workspace_id,
            document_id=doc.id,
            actor=actor,
        )

    assert store.rollbacks == 1
    assert store.rows == {}
    assert deleted_keys == []


def test_retry_upload_fast_path_failure_returns_success_and_schedules_retry(
    caplog: pytest.LogCaptureFixture,
) -> None:
    old_key = "ws/private-tenant/documents/old-transient.txt"
    old_sha = hash_object_key(old_key)

    def _fail_r2(key: str) -> bool:
        raise ServiceUnavailableError(f"R2 outage deleting {key}")

    store, _session, svc, doc, actor, deleted_keys = _make_retry_upload_fixture(
        old_key=old_key,
        delete_impl=_fail_r2,
    )

    with caplog.at_level(logging.WARNING, logger="nexora.documents"):
        resp = svc.retry_upload(
            workspace_id=doc.workspace_id,
            document_id=doc.id,
            actor=actor,
        )

    assert resp.document.upload_status == DocumentUploadStatus.AWAITING_UPLOAD
    assert resp.required_headers == {"Content-Type": "text/plain"}
    assert deleted_keys == [old_key]
    assert len(store.rows) == 1
    row = next(iter(store.rows.values()))
    assert row.object_key == old_key
    assert row.reason == "upload_retry_superseded"
    assert row.status == "pending"
    assert row.attempts == 1
    assert old_key not in caplog.text
    assert old_sha in caplog.text


def test_retry_upload_already_missing_old_key_marks_completed() -> None:
    old_key = "ws/tenant/documents/already-deleted.txt"
    store, _session, svc, doc, actor, deleted_keys = _make_retry_upload_fixture(
        old_key=old_key,
        delete_impl=lambda _k: False,
    )

    resp = svc.retry_upload(
        workspace_id=doc.workspace_id,
        document_id=doc.id,
        actor=actor,
    )

    assert resp.document.upload_status == DocumentUploadStatus.AWAITING_UPLOAD
    assert deleted_keys == [old_key]
    assert len(store.rows) == 1
    row = next(iter(store.rows.values()))
    assert row.object_key == old_key
    assert row.reason == "upload_retry_superseded"
    assert row.status == "completed"
