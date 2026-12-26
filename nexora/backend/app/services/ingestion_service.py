"""Durable, lease-fenced document ingestion pipeline and PostgreSQL recovery sweeper.

Final Phase 8 safety guarantees enforced here:
- Claim transactions (SELECT ... FOR UPDATE SKIP LOCKED) ALWAYS commit and close BEFORE
  downloading from R2, parsing files, or calling Gemini Embedding 2.
- A daemon heartbeat thread renews the lease using short-lived sessions and triggers a
  thread-safe abort event on any renewal failure so stale/slow workers discard results.
- Every stage transition, retry reschedule, failure update, and final commit checks
  (job_id, workspace_id, document_id, lease_token, lease_generation, lease_expires_at > NOW).
- Final commit also locks the document row and verifies doc.sha256_checksum == job.source_sha256
  so an outdated document version can never be indexed.
- Manual retries preserve prior job rows by inserting a new job with a fresh retry budget.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import random
import socket
import threading
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.exceptions import ConflictError
from app.db.session import get_session_factory, run_in_tracked_daemon_thread
from app.models.enums import DocumentFormat, DocumentUploadStatus, ProcessingStatus
from app.models.knowledge import Document, DocumentChunk, DocumentProcessingJob
from app.repositories.graph import capture_affected_edge_ids, run_post_provenance_cleanup
from app.repositories.identity import ActivityLogRepository, WorkspaceRepository
from app.repositories.tenant import ChunkRepository, DocumentRepository, ProcessingJobRepository
from app.schemas.documents import ProcessingJobSummary
from app.services.chunker import DocumentChunkDraft, chunk_segments
from app.services.document_parser import IngestionError, parse_document_bytes
from app.services.embedding_service import GeminiEmbeddingService, LeaseLostError
from app.services.r2_storage import R2StorageService

logger = logging.getLogger("nexora.ingestion")


def build_worker_owner_id() -> str:
    host = socket.gethostname()[:48]
    return f"{host}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def compute_retry_delay_seconds(
    attempt_count: int,
    *,
    base_delay_seconds: int,
    max_delay_seconds: int,
    jitter_ratio: float = 0.2,
) -> float:
    """Compute bounded exponential backoff with small uniform positive jitter."""
    exp = max(0, attempt_count - 1)
    raw = min(float(max_delay_seconds), float(base_delay_seconds) * (2**exp))
    jitter = random.uniform(0.0, raw * jitter_ratio) if jitter_ratio > 0 else 0.0
    return min(float(max_delay_seconds), raw + jitter)


def to_job_summary(
    job: DocumentProcessingJob | None,
    *,
    now: datetime | None = None,
) -> ProcessingJobSummary | None:
    if job is None:
        return None
    ref_now = now or datetime.now(UTC)
    is_active = job.status in {ProcessingStatus.EXTRACTING, ProcessingStatus.EMBEDDING}
    is_expired = bool(
        is_active and job.lease_expires_at is not None and job.lease_expires_at <= ref_now
    )
    return ProcessingJobSummary(
        id=job.id,
        document_id=job.document_id,
        status=job.status,
        attempt_count=job.attempt_count,
        max_attempts=job.max_attempts,
        lease_generation=job.lease_generation,
        lease_expires_at=job.lease_expires_at,
        is_lease_expired=is_expired,
        next_retry_at=job.next_retry_at,
        warnings=list(job.warnings_json or []),
        last_error=job.last_error,
        started_at=job.started_at,
        completed_at=job.completed_at,
        created_at=job.created_at,
    )


@dataclass(frozen=True)
class ClaimedJob:
    """Immutable snapshot returned after a claim transaction commits and closes."""

    job_id: uuid.UUID
    workspace_id: uuid.UUID
    document_id: uuid.UUID
    lease_token: uuid.UUID
    lease_generation: int
    attempt_count: int
    max_attempts: int
    source_sha256: str | None


def _snapshot_claim(job: DocumentProcessingJob) -> ClaimedJob:
    if job.lease_token is None:
        raise RuntimeError("Claimed job is missing lease_token.")
    return ClaimedJob(
        job_id=job.id,
        workspace_id=job.workspace_id,
        document_id=job.document_id,
        lease_token=job.lease_token,
        lease_generation=job.lease_generation,
        attempt_count=job.attempt_count,
        max_attempts=job.max_attempts,
        source_sha256=job.source_sha256,
    )


class _LeaseHeartbeat:
    """Background daemon renewing a job's DB lease and flagging loss immediately."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        claim: ClaimedJob,
        lease_seconds: int,
        renew_interval_seconds: int,
    ) -> None:
        self._session_factory = session_factory
        self._claim = claim
        self._lease_seconds = lease_seconds
        self._interval = max(1.0, float(renew_interval_seconds))
        self._stop_event = threading.Event()
        self.lease_lost = threading.Event()
        self._thread = threading.Thread(
            target=self._loop,
            name=f"nexora-lease-{claim.job_id.hex[:8]}",
            daemon=True,
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._thread.join(timeout=2.0)

    def is_lost(self) -> bool:
        return self.lease_lost.is_set()

    def assert_owned(self) -> None:
        if self.lease_lost.is_set():
            raise LeaseLostError("Worker lost its database lease during processing.")

    def _loop(self) -> None:
        while not self._stop_event.wait(self._interval):
            session = self._session_factory()
            try:
                jobs = ProcessingJobRepository(session)
                renewed = jobs.renew_lease(
                    job_id=self._claim.job_id,
                    workspace_id=self._claim.workspace_id,
                    document_id=self._claim.document_id,
                    lease_token=self._claim.lease_token,
                    lease_generation=self._claim.lease_generation,
                    now=datetime.now(UTC),
                    lease_seconds=self._lease_seconds,
                )
                session.commit()
                if not renewed:
                    logger.warning(
                        "Lease lost for job %s (gen=%d); aborting worker.",
                        self._claim.job_id,
                        self._claim.lease_generation,
                    )
                    self.lease_lost.set()
                    return
            except Exception as exc:
                session.rollback()
                logger.warning(
                    "Lease renewal error for job %s (%s); aborting worker conservatively.",
                    self._claim.job_id,
                    type(exc).__name__,
                )
                self.lease_lost.set()
                return
            finally:
                session.close()


def enqueue_ingestion_job(
    session: Session,
    *,
    doc: Document,
    actor_user_id: uuid.UUID | None,
    settings: Settings,
    manual_retry: bool = False,
    now: datetime | None = None,
) -> DocumentProcessingJob | None:
    """Enqueue a new pending job inside caller's transaction (idempotent or history-preserving).

    - Rejects unverified Phase 7 documents (ConflictError on manual retry; no-op otherwise).
    - Skips unchanged already-indexed documents on automatic post-confirm enqueue.
    - On manual retry, preserves prior job history by closing any expired-lease active row
      and inserting a brand-new pending row with a fresh retry budget.
    """
    ref_now = now or datetime.now(UTC)
    if doc.upload_status != DocumentUploadStatus.UPLOADED or not doc.storage_verified:
        if manual_retry:
            raise ConflictError(
                "Document must pass Phase 7 storage verification before indexing.",
                code="DOCUMENT_NOT_VERIFIED",
            )
        return None

    jobs = ProcessingJobRepository(session)
    audit = ActivityLogRepository(session)
    active = jobs.get_active_for_document(
        workspace_id=doc.workspace_id,
        document_id=doc.id,
        for_update=True,
    )

    if active is not None:
        is_expired_running = (
            active.status in {ProcessingStatus.EXTRACTING, ProcessingStatus.EMBEDDING}
            and active.lease_expires_at is not None
            and active.lease_expires_at <= ref_now
        )
        if not manual_retry:
            return active
        if not is_expired_running:
            raise ConflictError(
                "An ingestion job is already queued or running for this document.",
                code="INGESTION_ALREADY_ACTIVE",
            )
        # Preserve history of expired active job while freeing the partial unique slot.
        active.status = ProcessingStatus.FAILED
        active.lease_owner = None
        active.lease_token = None
        active.lease_expires_at = None
        active.next_retry_at = None
        active.completed_at = ref_now
        active.last_error = "Superseded by manual retry after worker lease expired."
        session.flush()

    if (
        not manual_retry
        and doc.processing_status == ProcessingStatus.INDEXED
        and doc.sha256_checksum is not None
        and doc.indexed_sha256 == doc.sha256_checksum
    ):
        return None

    new_job = DocumentProcessingJob(
        id=uuid.uuid4(),
        document_id=doc.id,
        workspace_id=doc.workspace_id,
        status=ProcessingStatus.PENDING,
        attempt_count=0,
        max_attempts=1 + settings.max_processing_retries,
        source_sha256=doc.sha256_checksum,
        lease_owner=None,
        lease_token=None,
        lease_generation=0,
        lease_expires_at=None,
        next_retry_at=None,
        warnings_json=[],
        last_error=None,
    )
    jobs.add(new_job)
    doc.processing_status = ProcessingStatus.PENDING
    doc.last_error = None
    audit.record(
        workspace_id=doc.workspace_id,
        actor_user_id=actor_user_id,
        action="document.ingestion_retried" if manual_retry else "document.ingestion_enqueued",
        resource_type="document",
        resource_id=doc.id,
        metadata={
            "job_id": str(new_job.id),
            "source_sha256": doc.sha256_checksum,
            "max_attempts": new_job.max_attempts,
        },
    )
    session.flush()
    return new_job


def _close_stream_safely(stream: object) -> None:
    close_fn = getattr(stream, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            logger.debug("Ignoring error closing R2 stream during ingestion.")


def _read_and_verify_r2_bytes(
    *,
    r2: R2StorageService,
    object_key: str,
    expected_sha256: str,
    max_bytes: int,
    should_abort: Any,
) -> bytes:
    meta = r2.head_object(object_key)
    if meta is None:
        raise IngestionError(
            "Verified source object is missing from Cloudflare R2.",
            code="SOURCE_OBJECT_MISSING",
            retryable=False,
        )
    if meta.content_length <= 0 or meta.content_length > max_bytes:
        raise IngestionError(
            "Source object size is invalid or exceeds the maximum upload limit.",
            code="SOURCE_SIZE_INVALID",
            retryable=False,
        )

    stream = r2.open_object_stream(object_key)
    hasher = hashlib.sha256()
    buf = bytearray()
    try:
        while True:
            if should_abort():
                raise LeaseLostError("Worker lost lease while downloading from R2.")
            chunk = stream.read(64 * 1024)
            if not chunk:
                break
            if len(buf) + len(chunk) > max_bytes:
                raise IngestionError(
                    "Source object exceeded maximum allowed size while streaming.",
                    code="SOURCE_SIZE_INVALID",
                    retryable=False,
                )
            hasher.update(chunk)
            buf.extend(chunk)
    finally:
        _close_stream_safely(stream)

    if hasher.hexdigest() != expected_sha256:
        raise IngestionError(
            "Stored object checksum no longer matches Phase 7 verification.",
            code="SOURCE_CHECKSUM_MISMATCH",
            retryable=False,
        )
    return bytes(buf)


class IngestionWorker:
    """Stateless fenced worker operating with short-lived sessions (zero locks over I/O)."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        settings: Settings,
        r2_storage: R2StorageService | None = None,
        embedding_service: GeminiEmbeddingService | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._r2 = r2_storage or R2StorageService(settings=settings)
        self._embeddings = embedding_service or GeminiEmbeddingService(settings=settings)

    def _sync_exhausted_documents(
        self,
        session: Session,
        exhausted_jobs: list[DocumentProcessingJob],
    ) -> None:
        if not exhausted_jobs:
            return
        docs = DocumentRepository(session)
        audit = ActivityLogRepository(session)
        for job in exhausted_jobs:
            doc = docs.get_in_workspace(
                entity_id=job.document_id,
                workspace_id=job.workspace_id,
            )
            if doc is not None:
                doc.processing_status = ProcessingStatus.FAILED
                doc.last_error = job.last_error
            audit.record(
                workspace_id=job.workspace_id,
                actor_user_id=None,
                action="document.ingestion_exhausted",
                resource_type="document",
                resource_id=job.document_id,
                metadata={"job_id": str(job.id), "attempt_count": job.attempt_count},
            )

    def claim_and_run_job(
        self,
        *,
        job_id: uuid.UUID,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
        owner_id: str | None = None,
    ) -> str:
        """Commit claim first (closing DB lock), then execute fenced pipeline."""
        lease_owner = owner_id or build_worker_owner_id()
        session = self._session_factory()
        claim: ClaimedJob | None = None
        try:
            jobs = ProcessingJobRepository(session)
            job, exhausted = jobs.claim_specific_job(
                job_id=job_id,
                workspace_id=workspace_id,
                document_id=document_id,
                now=datetime.now(UTC),
                lease_owner=lease_owner,
                lease_seconds=self._settings.ingestion_lease_seconds,
            )
            if job is None:
                session.commit()
                return "skipped"
            if exhausted:
                self._sync_exhausted_documents(session, [job])
                session.commit()
                return "exhausted"
            docs = DocumentRepository(session)
            doc = docs.get_in_workspace(entity_id=document_id, workspace_id=workspace_id)
            if doc is not None:
                doc.processing_status = ProcessingStatus.EXTRACTING
            claim = _snapshot_claim(job)
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

        return self._execute_claimed_job(claim)

    def _release_unexecuted_claims(self, claims: list[ClaimedJob]) -> int:
        """Fenced-release skipped claims so shutdown never burns retry attempts."""
        released = 0
        for claim in claims:
            session = self._session_factory()
            try:
                now = datetime.now(UTC)
                # Enforce canonical workspace -> document -> job lock order matching
                # _finalize_indexed_fenced() and document deletion flows to avoid deadlocks.
                WorkspaceRepository(session).get_by_id_for_update(claim.workspace_id)
                docs = DocumentRepository(session)
                locked_doc = docs.get_by_id_for_update(
                    document_id=claim.document_id,
                    workspace_id=claim.workspace_id,
                )
                jobs = ProcessingJobRepository(session)
                released_job = jobs.release_unexecuted_claim_fenced(
                    job_id=claim.job_id,
                    workspace_id=claim.workspace_id,
                    document_id=claim.document_id,
                    lease_token=claim.lease_token,
                    lease_generation=claim.lease_generation,
                    now=now,
                )
                if released_job is None:
                    session.rollback()
                    continue

                if (
                    locked_doc is not None
                    and locked_doc.processing_status == ProcessingStatus.EXTRACTING
                ):
                    locked_doc.processing_status = ProcessingStatus.PENDING
                session.commit()
                released += 1
            except Exception as exc:
                session.rollback()
                logger.warning(
                    "Failed to release unexecuted ingestion claim %s (%s).",
                    claim.job_id,
                    type(exc).__name__,
                )
            finally:
                session.close()
        return released

    def sweep_once(
        self,
        *,
        owner_id: str | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> int:
        """Discover eligible pending/expired jobs, commit claims FIRST, then run each."""
        if should_stop is not None and should_stop():
            return 0
        lease_owner = owner_id or build_worker_owner_id()
        claims: list[ClaimedJob] = []
        session = self._session_factory()
        try:
            jobs = ProcessingJobRepository(session)
            claimed, exhausted = jobs.claim_eligible_jobs(
                now=datetime.now(UTC),
                lease_owner=lease_owner,
                lease_seconds=self._settings.ingestion_lease_seconds,
                batch_size=self._settings.ingestion_recovery_batch_size,
            )
            if exhausted:
                self._sync_exhausted_documents(session, exhausted)
            docs = DocumentRepository(session)
            for job in claimed:
                doc = docs.get_in_workspace(
                    entity_id=job.document_id,
                    workspace_id=job.workspace_id,
                )
                if doc is not None:
                    doc.processing_status = ProcessingStatus.EXTRACTING
                claims.append(_snapshot_claim(job))
            session.commit()
        except Exception:
            session.rollback()
            logger.exception("Ingestion recovery sweep claim transaction failed.")
            return 0
        finally:
            session.close()

        processed = 0
        for idx, claim in enumerate(claims):
            if should_stop is not None and should_stop():
                released = self._release_unexecuted_claims(claims[idx:])
                logger.info(
                    "Recovery sweeper stopping cooperatively; released %d/%d unexecuted claim(s).",
                    released,
                    len(claims) - idx,
                )
                break
            self._execute_claimed_job(claim)
            processed += 1
        return processed

    def _load_verified_source_meta(self, claim: ClaimedJob) -> tuple[str, DocumentFormat, str]:
        session = self._session_factory()
        try:
            docs = DocumentRepository(session)
            doc = docs.get_in_workspace(
                entity_id=claim.document_id,
                workspace_id=claim.workspace_id,
            )
            if doc is None:
                raise IngestionError(
                    "Document was deleted before ingestion completed.",
                    code="DOCUMENT_NOT_FOUND",
                    retryable=False,
                )
            if doc.upload_status != DocumentUploadStatus.UPLOADED or not doc.storage_verified:
                raise IngestionError(
                    "Document has not passed Phase 7 storage verification.",
                    code="DOCUMENT_NOT_VERIFIED",
                    retryable=False,
                )
            if not doc.sha256_checksum or (
                claim.source_sha256 and doc.sha256_checksum != claim.source_sha256
            ):
                raise IngestionError(
                    "Document version changed while queued; stale ingestion aborted.",
                    code="SOURCE_VERSION_CHANGED",
                    retryable=False,
                )
            return doc.r2_object_key, doc.format, doc.sha256_checksum
        finally:
            session.close()

    def _transition_to_embedding(self, claim: ClaimedJob) -> bool:
        session = self._session_factory()
        try:
            jobs = ProcessingJobRepository(session)
            ok = jobs.transition_stage_fenced(
                job_id=claim.job_id,
                workspace_id=claim.workspace_id,
                document_id=claim.document_id,
                lease_token=claim.lease_token,
                lease_generation=claim.lease_generation,
                new_status=ProcessingStatus.EMBEDDING,
                now=datetime.now(UTC),
                lease_seconds=self._settings.ingestion_lease_seconds,
            )
            if ok:
                docs = DocumentRepository(session)
                doc = docs.get_in_workspace(
                    entity_id=claim.document_id,
                    workspace_id=claim.workspace_id,
                )
                if doc is not None:
                    doc.processing_status = ProcessingStatus.EMBEDDING
            session.commit()
            return ok
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _finalize_indexed_fenced(
        self,
        claim: ClaimedJob,
        *,
        expected_sha256: str,
        drafts: list[DocumentChunkDraft],
        vectors: list[list[float]],
        warnings: list[str],
    ) -> str:
        """Atomic final commit verifying BOTH lease fence AND doc.sha256_checksum freshness."""
        session = self._session_factory()
        try:
            now = datetime.now(UTC)
            # Enforce strict workspace -> document -> job lock order to prevent deadlocks.
            WorkspaceRepository(session).get_by_id_for_update(claim.workspace_id)
            docs = DocumentRepository(session)
            locked_doc = docs.get_by_id_for_update(
                document_id=claim.document_id,
                workspace_id=claim.workspace_id,
            )
            jobs = ProcessingJobRepository(session)
            locked_job = jobs.lock_for_fenced_commit(
                job_id=claim.job_id,
                workspace_id=claim.workspace_id,
                document_id=claim.document_id,
                lease_token=claim.lease_token,
                lease_generation=claim.lease_generation,
                now=now,
            )
            if locked_job is None:
                session.rollback()
                return "lease_lost"

            if (
                locked_doc is None
                or locked_doc.upload_status != DocumentUploadStatus.UPLOADED
                or not locked_doc.storage_verified
                or locked_doc.sha256_checksum != expected_sha256
                or (
                    locked_job.source_sha256 is not None
                    and locked_doc.sha256_checksum != locked_job.source_sha256
                )
            ):
                locked_job.status = ProcessingStatus.FAILED
                locked_job.lease_owner = None
                locked_job.lease_token = None
                locked_job.lease_expires_at = None
                locked_job.next_retry_at = None
                locked_job.completed_at = now
                locked_job.last_error = (
                    "Document version changed during indexing; uncommitted chunks discarded."
                )
                session.commit()
                return "source_changed"

            chunk_rows = [
                DocumentChunk(
                    id=uuid.uuid4(),
                    document_id=claim.document_id,
                    workspace_id=claim.workspace_id,
                    chunk_index=draft.chunk_index,
                    content=draft.content,
                    page_or_slide_number=draft.page_or_slide_number,
                    heading_path=draft.heading_path,
                    token_count=draft.token_count,
                    content_sha256=draft.content_sha256,
                    embedding=vec,
                )
                for draft, vec in zip(drafts, vectors, strict=True)
            ]

            # Step 1: Capture affected edge IDs BEFORE replacing chunks cascades provenance.
            affected_edge_ids = capture_affected_edge_ids(
                session,
                workspace_id=claim.workspace_id,
                document_id=claim.document_id,
            )

            # Step 2: Replace chunks and flush cascade removal of old chunk mentions/evidence.
            chunks_repo = ChunkRepository(session)
            chunks_repo.replace_for_document(
                workspace_id=claim.workspace_id,
                document_id=claim.document_id,
                chunks=chunk_rows,
            )
            session.flush()

            # Steps 3-5: Delete empty verified edges, recalculate surviving, prune orphans.
            cleanup = run_post_provenance_cleanup(
                session,
                workspace_id=claim.workspace_id,
                affected_edge_ids=affected_edge_ids,
            )

            # Step 6: Update document processing & graph extraction status/hashes.
            previous_graph_status = locked_doc.graph_status
            locked_doc.processing_status = ProcessingStatus.INDEXED
            locked_doc.chunk_count = len(chunk_rows)
            locked_doc.indexed_sha256 = expected_sha256
            locked_doc.last_error = None
            if previous_graph_status == "indexed":
                locked_doc.graph_status = "stale"
                locked_doc.graph_indexed_sha256 = None
                locked_doc.graph_last_error = None

            locked_job.status = ProcessingStatus.INDEXED
            locked_job.warnings_json = warnings
            locked_job.last_error = None
            locked_job.lease_owner = None
            locked_job.lease_token = None
            locked_job.lease_expires_at = None
            locked_job.next_retry_at = None
            locked_job.completed_at = now

            # Step 7: Record metadata-only audit events atomically.
            audit_repo = ActivityLogRepository(session)
            audit_repo.record(
                workspace_id=claim.workspace_id,
                actor_user_id=None,
                action="document.indexed",
                resource_type="document",
                resource_id=claim.document_id,
                metadata={
                    "job_id": str(claim.job_id),
                    "chunk_count": len(chunk_rows),
                    "warning_count": len(warnings),
                    "indexed_sha256": expected_sha256,
                },
            )
            if (
                affected_edge_ids
                or cleanup.edges_removed
                or cleanup.nodes_removed
                or previous_graph_status == "indexed"
            ):
                audit_repo.record(
                    workspace_id=claim.workspace_id,
                    actor_user_id=None,
                    action="knowledge_graph.invalidated",
                    resource_type="document",
                    resource_id=claim.document_id,
                    metadata={
                        "reason": "document_reindexed",
                        "indexed_sha256": expected_sha256,
                        "graph_edges_removed": cleanup.edges_removed,
                        "graph_edges_recalculated": cleanup.edges_recalculated,
                        "graph_nodes_removed": cleanup.nodes_removed,
                    },
                )
            session.commit()
            return "indexed"
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _finalize_error_fenced(self, claim: ClaimedJob, err: IngestionError) -> str:
        """Schedule retry or fail terminally ONLY if caller still owns the valid lease."""
        session = self._session_factory()
        try:
            now = datetime.now(UTC)
            jobs = ProcessingJobRepository(session)
            locked_job = jobs.lock_for_fenced_commit(
                job_id=claim.job_id,
                workspace_id=claim.workspace_id,
                document_id=claim.document_id,
                lease_token=claim.lease_token,
                lease_generation=claim.lease_generation,
                now=now,
            )
            if locked_job is None:
                session.rollback()
                return "lease_lost"

            docs = DocumentRepository(session)
            locked_doc = docs.get_by_id_for_update(
                document_id=claim.document_id,
                workspace_id=claim.workspace_id,
            )
            sanitized = err.message[:500]
            can_retry = err.retryable and locked_job.attempt_count < locked_job.max_attempts

            locked_job.lease_owner = None
            locked_job.lease_token = None
            locked_job.lease_expires_at = None
            locked_job.last_error = sanitized

            if can_retry:
                delay = compute_retry_delay_seconds(
                    locked_job.attempt_count,
                    base_delay_seconds=self._settings.ingestion_retry_base_delay_seconds,
                    max_delay_seconds=self._settings.ingestion_retry_max_delay_seconds,
                )
                locked_job.status = ProcessingStatus.PENDING
                locked_job.next_retry_at = now + timedelta(seconds=delay)
                if locked_doc is not None:
                    locked_doc.processing_status = ProcessingStatus.PENDING
                    locked_doc.last_error = sanitized
                ActivityLogRepository(session).record(
                    workspace_id=claim.workspace_id,
                    actor_user_id=None,
                    action="document.ingestion_retry_scheduled",
                    resource_type="document",
                    resource_id=claim.document_id,
                    metadata={
                        "job_id": str(claim.job_id),
                        "attempt_count": locked_job.attempt_count,
                        "code": err.code,
                    },
                )
                session.commit()
                return "retry_scheduled"

            locked_job.status = ProcessingStatus.FAILED
            locked_job.next_retry_at = None
            locked_job.completed_at = now
            if locked_doc is not None:
                locked_doc.processing_status = ProcessingStatus.FAILED
                locked_doc.last_error = sanitized
            ActivityLogRepository(session).record(
                workspace_id=claim.workspace_id,
                actor_user_id=None,
                action="document.ingestion_failed",
                resource_type="document",
                resource_id=claim.document_id,
                metadata={
                    "job_id": str(claim.job_id),
                    "attempt_count": locked_job.attempt_count,
                    "code": err.code,
                },
            )
            session.commit()
            return "failed"
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _execute_claimed_job(self, claim: ClaimedJob) -> str:
        heartbeat = _LeaseHeartbeat(
            session_factory=self._session_factory,
            claim=claim,
            lease_seconds=self._settings.ingestion_lease_seconds,
            renew_interval_seconds=self._settings.ingestion_lease_renew_interval_seconds,
        )
        heartbeat.start()
        try:
            object_key, doc_format, verified_sha256 = self._load_verified_source_meta(claim)
            heartbeat.assert_owned()

            max_bytes = self._settings.max_upload_size_mb * 1024 * 1024
            try:
                content = _read_and_verify_r2_bytes(
                    r2=self._r2,
                    object_key=object_key,
                    expected_sha256=verified_sha256,
                    max_bytes=max_bytes,
                    should_abort=heartbeat.is_lost,
                )
            except LeaseLostError:
                raise
            except IngestionError:
                raise
            except Exception as exc:
                raise IngestionError(
                    "Unable to read source object from Cloudflare R2.",
                    code="R2_READ_FAILED",
                    retryable=True,
                ) from exc

            heartbeat.assert_owned()
            extracted = parse_document_bytes(
                content,
                doc_format,
                max_pdf_pages=self._settings.ingestion_max_pdf_pages,
                max_pptx_slides=self._settings.ingestion_max_pptx_slides,
                max_extracted_chars=self._settings.ingestion_max_extracted_chars,
            )
            drafts = chunk_segments(
                extracted.segments,
                chunk_size_tokens=self._settings.rag_chunk_size_tokens,
                chunk_overlap_tokens=self._settings.rag_chunk_overlap_tokens,
                max_chunks=self._settings.ingestion_max_chunks_per_document,
            )

            heartbeat.assert_owned()
            if not self._transition_to_embedding(claim):
                return "lease_lost"

            vectors = self._embeddings.embed_documents(
                [draft.content for draft in drafts],
                should_abort=heartbeat.is_lost,
            )
            heartbeat.assert_owned()

            return self._finalize_indexed_fenced(
                claim,
                expected_sha256=verified_sha256,
                drafts=drafts,
                vectors=vectors,
                warnings=extracted.warnings,
            )
        except LeaseLostError:
            logger.warning(
                "Discarding uncommitted results for job %s (lease lost).",
                claim.job_id,
            )
            return "lease_lost"
        except IngestionError as exc:
            return self._finalize_error_fenced(claim, exc)
        except Exception as exc:
            logger.exception("Unexpected ingestion failure for job %s (%s)", claim.job_id, exc)
            return self._finalize_error_fenced(
                claim,
                IngestionError(
                    "Unexpected error during document ingestion.",
                    code="UNEXPECTED_INGESTION_ERROR",
                    retryable=False,
                ),
            )
        finally:
            heartbeat.stop()


def dispatch_ingestion_job(
    *,
    job_id: uuid.UUID,
    workspace_id: uuid.UUID,
    document_id: uuid.UUID,
    settings: Settings,
) -> None:
    """FastAPI BackgroundTasks entrypoint opening fresh DB sessions per step."""
    factory = get_session_factory(settings)
    if factory is None:
        return
    worker = IngestionWorker(session_factory=factory, settings=settings)
    worker.claim_and_run_job(
        job_id=job_id,
        workspace_id=workspace_id,
        document_id=document_id,
    )


async def _mirror_stop_event(
    async_stop: asyncio.Event,
    thread_stop: threading.Event,
) -> None:
    await async_stop.wait()
    thread_stop.set()


async def run_recovery_sweeper(
    stop_event: asyncio.Event,
    settings: Settings,
    *,
    thread_stop_event: threading.Event | None = None,
) -> None:
    """Lifespan-managed startup + periodic PostgreSQL recovery loop (no Redis/Celery)."""
    if not settings.ingestion_recovery_enabled:
        return

    worker_stop = thread_stop_event or threading.Event()
    mirror_task: asyncio.Task[None] | None = None
    if thread_stop_event is None:
        if stop_event.is_set():
            worker_stop.set()
        mirror_task = asyncio.create_task(_mirror_stop_event(stop_event, worker_stop))

    interval = max(5, settings.ingestion_recovery_interval_seconds)
    try:
        while not stop_event.is_set() and not worker_stop.is_set():
            factory = get_session_factory(settings)
            if stop_event.is_set():
                worker_stop.set()
            if factory is not None and not stop_event.is_set() and not worker_stop.is_set():
                worker = IngestionWorker(session_factory=factory, settings=settings)
                try:
                    count = await run_in_tracked_daemon_thread(
                        lambda w=worker: w.sweep_once(should_stop=worker_stop.is_set),
                        thread_name="nexora-ingestion-recovery",
                    )
                    if count > 0:
                        logger.info(
                            "Recovery sweeper processed %d eligible ingestion job(s).", count
                        )
                except Exception as exc:
                    logger.warning("Recovery sweeper iteration failed (%s).", type(exc).__name__)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
            except TimeoutError:
                continue
    finally:
        worker_stop.set()
        if mirror_task is not None:
            mirror_task.cancel()
            with suppress(asyncio.CancelledError):
                await mirror_task
