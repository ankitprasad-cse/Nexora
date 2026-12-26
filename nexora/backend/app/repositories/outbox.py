"""PostgreSQL repository for the durable R2 orphan-deletion outbox (Phase 17 M2).

Guarantees:
- Atomic enqueue inside the caller's DB transaction with partial-unique deduplication
  on active ``object_key_sha256`` values so duplicate enqueues never abort the outer
  transaction.
- Disjoint concurrent claims via ``SELECT ... FOR UPDATE SKIP LOCKED`` with a distinct
  ``lease_token`` per row and monotonically increasing ``lease_generation``.
- Strict fenced updates verifying ``(id, status='leasing', lease_token, lease_generation)``
  so stale workers can never overwrite reclaimed jobs.
- Safe terminal failure inspection, explicit operator requeue (handling active-key
  unique conflicts cleanly), and explicit acknowledgement.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import delete, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.reliability import PendingStorageDeletion
from app.services.storage_deletion import hash_object_key

RequeueStatus = Literal["requeued", "not_found", "not_terminal", "active_conflict", "acknowledged"]


def _utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class OutboxClaim:
    """Immutable lease snapshot handed to outbox workers outside DB row locks."""

    id: uuid.UUID
    workspace_id: uuid.UUID | None
    document_id: uuid.UUID | None
    object_key: str
    object_key_sha256: str
    reason: str
    attempts: int
    max_attempts: int
    lease_token: uuid.UUID
    lease_generation: int


@dataclass(frozen=True)
class RequeueResult:
    """Outcome of an explicit operator requeue or acknowledgement operation."""

    status: RequeueStatus
    row_id: uuid.UUID
    object_key_sha256: str | None
    message: str


def _row_to_claim(row: PendingStorageDeletion, token: uuid.UUID) -> OutboxClaim:
    return OutboxClaim(
        id=row.id,
        workspace_id=row.workspace_id,
        document_id=row.document_id,
        object_key=row.object_key,
        object_key_sha256=row.object_key_sha256,
        reason=row.reason,
        attempts=row.attempts,
        max_attempts=row.max_attempts,
        lease_token=token,
        lease_generation=row.lease_generation,
    )


class OutboxRepository:
    """Data access layer for ``pending_storage_deletions``."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def enqueue_object_deletion(
        self,
        *,
        workspace_id: uuid.UUID | None,
        document_id: uuid.UUID | None,
        object_key: str,
        reason: str,
        max_attempts: int = 10,
        now: datetime | None = None,
    ) -> uuid.UUID | None:
        """Atomically enqueue an R2 object key inside the caller's open transaction.

        Uses ``ON CONFLICT ... WHERE status IN ('pending', 'leasing') DO NOTHING`` so
        duplicate active keys are safely deduplicated without failing the surrounding
        metadata-deletion transaction. Returns the inserted row UUID, or ``None`` if an
        active cleanup row already exists for the same ``object_key_sha256``.
        """
        cleaned_key = object_key.strip()
        if not cleaned_key:
            raise ValueError("object_key cannot be blank.")
        cleaned_reason = reason.strip()[:48]
        if not cleaned_reason:
            raise ValueError("reason cannot be blank.")
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1.")

        ts = now or _utcnow()
        new_id = uuid.uuid4()
        key_sha256 = hash_object_key(cleaned_key)

        stmt = (
            pg_insert(PendingStorageDeletion)
            .values(
                id=new_id,
                workspace_id=workspace_id,
                document_id=document_id,
                object_key=cleaned_key,
                object_key_sha256=key_sha256,
                reason=cleaned_reason,
                status="pending",
                attempts=0,
                max_attempts=max_attempts,
                next_attempt_at=ts,
                lease_token=None,
                lease_generation=0,
                lease_expires_at=None,
                last_error_code=None,
                created_at=ts,
                updated_at=ts,
                completed_at=None,
            )
            .on_conflict_do_nothing(
                index_elements=[PendingStorageDeletion.object_key_sha256],
                index_where=text("status IN ('pending', 'leasing')"),
            )
            .returning(PendingStorageDeletion.id)
        )
        return self.session.execute(stmt).scalar_one_or_none()

    def claim_by_id(
        self,
        *,
        outbox_id: uuid.UUID,
        lease_seconds: int,
        now: datetime | None = None,
    ) -> OutboxClaim | None:
        """Claim a single eligible outbox row with ``FOR UPDATE SKIP LOCKED``."""
        if lease_seconds < 1:
            raise ValueError("lease_seconds must be >= 1.")
        ts = now or _utcnow()
        stmt = (
            select(PendingStorageDeletion)
            .where(
                PendingStorageDeletion.id == outbox_id,
                (
                    (PendingStorageDeletion.status == "pending")
                    & (PendingStorageDeletion.next_attempt_at <= ts)
                )
                | (
                    (PendingStorageDeletion.status == "leasing")
                    & (PendingStorageDeletion.lease_expires_at <= ts)
                ),
            )
            .with_for_update(skip_locked=True)
        )
        row = self.session.execute(stmt).scalar_one_or_none()
        if row is None:
            return None

        token = uuid.uuid4()
        row.status = "leasing"
        row.lease_token = token
        row.lease_generation = int(row.lease_generation) + 1
        row.lease_expires_at = ts + timedelta(seconds=lease_seconds)
        row.updated_at = ts
        self.session.flush()
        return _row_to_claim(row, token)

    def claim_batch(
        self,
        *,
        batch_size: int,
        lease_seconds: int,
        now: datetime | None = None,
    ) -> list[OutboxClaim]:
        """Claim up to ``batch_size`` eligible or lease-expired rows disjointly."""
        if batch_size < 1:
            raise ValueError("batch_size must be >= 1.")
        if lease_seconds < 1:
            raise ValueError("lease_seconds must be >= 1.")
        ts = now or _utcnow()
        stmt = (
            select(PendingStorageDeletion)
            .where(
                (
                    (PendingStorageDeletion.status == "pending")
                    & (PendingStorageDeletion.next_attempt_at <= ts)
                )
                | (
                    (PendingStorageDeletion.status == "leasing")
                    & (PendingStorageDeletion.lease_expires_at <= ts)
                )
            )
            .order_by(
                PendingStorageDeletion.next_attempt_at.asc(),
                PendingStorageDeletion.created_at.asc(),
            )
            .limit(batch_size)
            .with_for_update(skip_locked=True)
        )
        rows = list(self.session.execute(stmt).scalars().all())
        claims: list[OutboxClaim] = []
        expires_at = ts + timedelta(seconds=lease_seconds)
        for row in rows:
            token = uuid.uuid4()
            row.status = "leasing"
            row.lease_token = token
            row.lease_generation = int(row.lease_generation) + 1
            row.lease_expires_at = expires_at
            row.updated_at = ts
            claims.append(_row_to_claim(row, token))
        if claims:
            self.session.flush()
        return claims

    def mark_completed_fenced(
        self,
        claim: OutboxClaim,
        *,
        now: datetime | None = None,
    ) -> bool:
        """Mark a leased outbox row completed strictly if the lease fence still matches."""
        ts = now or _utcnow()
        stmt = (
            update(PendingStorageDeletion)
            .where(
                PendingStorageDeletion.id == claim.id,
                PendingStorageDeletion.status == "leasing",
                PendingStorageDeletion.lease_token == claim.lease_token,
                PendingStorageDeletion.lease_generation == claim.lease_generation,
            )
            .values(
                status="completed",
                completed_at=ts,
                lease_token=None,
                lease_expires_at=None,
                last_error_code=None,
                updated_at=ts,
            )
        )
        result = self.session.execute(stmt)
        return int(result.rowcount or 0) == 1

    def mark_failure_fenced(
        self,
        claim: OutboxClaim,
        *,
        error_code: str,
        retryable: bool,
        retry_delay_seconds: float,
        now: datetime | None = None,
    ) -> Literal["pending", "failed_terminal"] | None:
        """Record a failed attempt strictly under lease fence; escalate at ``max_attempts``."""
        ts = now or _utcnow()
        next_attempts = claim.attempts + 1
        safe_code = error_code[:64] if error_code else "UnknownError"
        is_terminal = (not retryable) or next_attempts >= claim.max_attempts

        if is_terminal:
            values = {
                "status": "failed_terminal",
                "attempts": next_attempts,
                "lease_token": None,
                "lease_expires_at": None,
                "last_error_code": safe_code,
                "updated_at": ts,
            }
            target_status: Literal["pending", "failed_terminal"] = "failed_terminal"
        else:
            delay = max(1.0, retry_delay_seconds)
            values = {
                "status": "pending",
                "attempts": next_attempts,
                "next_attempt_at": ts + timedelta(seconds=delay),
                "lease_token": None,
                "lease_expires_at": None,
                "last_error_code": safe_code,
                "updated_at": ts,
            }
            target_status = "pending"

        stmt = (
            update(PendingStorageDeletion)
            .where(
                PendingStorageDeletion.id == claim.id,
                PendingStorageDeletion.status == "leasing",
                PendingStorageDeletion.lease_token == claim.lease_token,
                PendingStorageDeletion.lease_generation == claim.lease_generation,
            )
            .values(**values)
        )
        result = self.session.execute(stmt)
        if int(result.rowcount or 0) != 1:
            return None
        return target_status

    def prune_completed(
        self,
        *,
        retention_days: int = 7,
        batch_size: int = 500,
        now: datetime | None = None,
    ) -> int:
        """Delete bounded batches of ``completed`` rows older than ``retention_days``.

        Never touches ``pending``, ``leasing``, or ``failed_terminal`` rows.
        """
        if retention_days < 1:
            raise ValueError("retention_days must be >= 1.")
        if batch_size < 1:
            raise ValueError("batch_size must be >= 1.")
        cutoff = (now or _utcnow()) - timedelta(days=retention_days)
        candidate_ids = (
            select(PendingStorageDeletion.id)
            .where(
                PendingStorageDeletion.status == "completed",
                PendingStorageDeletion.completed_at <= cutoff,
            )
            .order_by(PendingStorageDeletion.completed_at.asc())
            .limit(batch_size)
        )
        stmt = delete(PendingStorageDeletion).where(PendingStorageDeletion.id.in_(candidate_ids))
        result = self.session.execute(stmt)
        return int(result.rowcount or 0)

    def list_terminal_failures(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> list[PendingStorageDeletion]:
        """List terminal dead-letter rows ordered newest-updated first."""
        stmt = (
            select(PendingStorageDeletion)
            .where(PendingStorageDeletion.status == "failed_terminal")
            .order_by(
                PendingStorageDeletion.updated_at.desc(),
                PendingStorageDeletion.created_at.desc(),
            )
            .limit(max(1, min(limit, 500)))
            .offset(max(0, offset))
        )
        return list(self.session.execute(stmt).scalars().all())

    def requeue_terminal(
        self,
        *,
        outbox_id: uuid.UUID,
        now: datetime | None = None,
    ) -> RequeueResult:
        """Explicitly requeue one ``failed_terminal`` row while handling active-key conflicts.

        Preserves monotonic ``lease_generation`` and uses a savepoint to handle concurrent
        active-key unique-index conflicts without failing or corrupting existing active rows.
        """
        ts = now or _utcnow()
        row = self.session.execute(
            select(PendingStorageDeletion)
            .where(PendingStorageDeletion.id == outbox_id)
            .with_for_update()
        ).scalar_one_or_none()

        if row is None:
            return RequeueResult(
                status="not_found",
                row_id=outbox_id,
                object_key_sha256=None,
                message="Outbox record was not found.",
            )

        if row.status != "failed_terminal":
            return RequeueResult(
                status="not_terminal",
                row_id=row.id,
                object_key_sha256=row.object_key_sha256,
                message=f"Record status is '{row.status}', not 'failed_terminal'.",
            )

        active_conflict = self.session.execute(
            select(PendingStorageDeletion.id)
            .where(
                PendingStorageDeletion.object_key_sha256 == row.object_key_sha256,
                PendingStorageDeletion.status.in_(("pending", "leasing")),
                PendingStorageDeletion.id != row.id,
            )
            .limit(1)
        ).scalar_one_or_none()
        if active_conflict is not None:
            return RequeueResult(
                status="active_conflict",
                row_id=row.id,
                object_key_sha256=row.object_key_sha256,
                message=(
                    "Cannot requeue: an active pending/leasing cleanup already exists "
                    f"for object_key_sha256={row.object_key_sha256}."
                ),
            )

        try:
            with self.session.begin_nested():
                row.status = "pending"
                row.attempts = 0
                row.next_attempt_at = ts
                row.lease_token = None
                row.lease_expires_at = None
                row.last_error_code = None
                row.updated_at = ts
                self.session.flush()
        except IntegrityError:
            return RequeueResult(
                status="active_conflict",
                row_id=row.id,
                object_key_sha256=row.object_key_sha256,
                message=(
                    "Cannot requeue due to concurrent active cleanup conflict "
                    f"for object_key_sha256={row.object_key_sha256}."
                ),
            )

        return RequeueResult(
            status="requeued",
            row_id=row.id,
            object_key_sha256=row.object_key_sha256,
            message="Terminal outbox record requeued to 'pending'.",
        )

    def acknowledge_terminal(
        self,
        *,
        outbox_id: uuid.UUID,
        now: datetime | None = None,
    ) -> RequeueResult:
        """Explicitly acknowledge one ``failed_terminal`` row after operator verification."""
        ts = now or _utcnow()
        row = self.session.execute(
            select(PendingStorageDeletion)
            .where(PendingStorageDeletion.id == outbox_id)
            .with_for_update()
        ).scalar_one_or_none()

        if row is None:
            return RequeueResult(
                status="not_found",
                row_id=outbox_id,
                object_key_sha256=None,
                message="Outbox record was not found.",
            )

        if row.status != "failed_terminal":
            return RequeueResult(
                status="not_terminal",
                row_id=row.id,
                object_key_sha256=row.object_key_sha256,
                message=f"Record status is '{row.status}', not 'failed_terminal'.",
            )

        row.status = "completed"
        row.completed_at = ts
        row.lease_token = None
        row.lease_expires_at = None
        row.last_error_code = "operator_acknowledged"
        row.updated_at = ts
        self.session.flush()

        return RequeueResult(
            status="acknowledged",
            row_id=row.id,
            object_key_sha256=row.object_key_sha256,
            message="Terminal outbox record explicitly acknowledged as completed.",
        )
