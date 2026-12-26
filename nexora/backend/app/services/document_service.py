"""Document upload lifecycle, streaming verification, RBAC deletion, and R2 coordination."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.exceptions import (
    ConflictError,
    ForbiddenWorkspaceError,
    ResourceNotFoundError,
    UnprocessableDocumentError,
)
from app.models.enums import DocumentFormat, DocumentUploadStatus, ProcessingStatus, WorkspaceRole
from app.models.identity import User
from app.models.knowledge import Document, DocumentProcessingJob
from app.repositories.graph import capture_affected_edge_ids, run_post_provenance_cleanup
from app.repositories.identity import ActivityLogRepository, WorkspaceRepository
from app.repositories.outbox import OutboxRepository
from app.repositories.tenant import (
    CollectionRepository,
    DocumentRepository,
    ProcessingJobRepository,
)
from app.schemas.documents import (
    DocumentDownloadUrlResponse,
    DocumentResponse,
    DocumentStatusResponse,
    DocumentUploadUrlResponse,
    StaleCleanupResponse,
)
from app.services.base import BaseService
from app.services.file_validation import (
    generate_r2_object_key,
    inspect_streamed_object,
    validate_upload_declaration,
)
from app.services.ingestion_service import enqueue_ingestion_job, to_job_summary
from app.services.outbox_worker import compute_retry_backoff_seconds, sanitize_error_code
from app.services.r2_storage import R2StorageService
from app.services.storage_deletion import hash_object_key

logger = logging.getLogger("nexora.documents")


def _default_title_from_filename(filename: str) -> str:
    stem = PurePosixPath(filename).stem.strip()
    return (stem or filename)[:300]


def _close_stream_safely(stream: object) -> None:
    close_fn = getattr(stream, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            logger.debug("Ignoring error closing R2 response stream.")


class DocumentService(BaseService):
    """Coordinates three-step presigned R2 uploads, mandatory verification, and CRUD."""

    def __init__(
        self,
        session: Session,
        r2_storage: R2StorageService,
        settings: Settings | None = None,
    ) -> None:
        super().__init__(settings)
        self.session = session
        self.r2 = r2_storage
        self.documents = DocumentRepository(session)
        self.collections = CollectionRepository(session)
        self.jobs = ProcessingJobRepository(session)
        self.audit = ActivityLogRepository(session)
        self.outbox = OutboxRepository(session)

    def _to_document_response(
        self,
        doc: Document,
        latest_job: DocumentProcessingJob | None = None,
    ) -> DocumentResponse:
        resp = DocumentResponse.model_validate(doc)
        if latest_job is not None:
            resp.latest_job = to_job_summary(latest_job)
        return resp

    def _to_status_response(
        self,
        doc: Document,
        latest_job: DocumentProcessingJob | None = None,
    ) -> DocumentStatusResponse:
        return DocumentStatusResponse(
            document_id=doc.id,
            workspace_id=doc.workspace_id,
            upload_status=doc.upload_status,
            storage_verified=doc.storage_verified,
            processing_status=doc.processing_status,
            chunk_count=doc.chunk_count,
            sha256_checksum=doc.sha256_checksum,
            indexed_sha256=doc.indexed_sha256,
            last_error=doc.last_error,
            latest_job=to_job_summary(latest_job),
        )

    def _max_upload_bytes(self) -> int:
        return self.settings.max_upload_size_mb * 1024 * 1024

    def _require_document(
        self,
        *,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
        for_update: bool = False,
    ) -> Document:
        if for_update:
            doc = self.documents.get_by_id_for_update(
                document_id=document_id,
                workspace_id=workspace_id,
            )
        else:
            doc = self.documents.get_in_workspace(
                entity_id=document_id,
                workspace_id=workspace_id,
            )
        if doc is None:
            raise ResourceNotFoundError("Document was not found in this workspace.")
        return doc

    def _require_collection_in_workspace(
        self,
        *,
        workspace_id: uuid.UUID,
        collection_id: uuid.UUID | None,
    ) -> None:
        if collection_id is None:
            return
        if not self.collections.exists_in_workspace(
            collection_id=collection_id,
            workspace_id=workspace_id,
        ):
            raise ResourceNotFoundError("Target collection was not found in this workspace.")

    def _safe_delete_untrusted_object(self, object_key: str) -> None:
        try:
            self.r2.delete_object(object_key)
        except Exception as exc:
            logger.warning(
                "Failed to delete untrusted R2 object during cleanup (%s).",
                type(exc).__name__,
            )

    def _mark_failed_and_commit(self, doc: Document, error_message: str) -> None:
        doc.upload_status = DocumentUploadStatus.FAILED
        doc.storage_verified = False
        doc.sha256_checksum = None
        doc.uploaded_at = None
        doc.last_error = error_message[:500]
        try:
            self.session.commit()
        except Exception:
            self.session.rollback()
            raise

    def create_upload_url(
        self,
        *,
        workspace_id: uuid.UUID,
        actor: User,
        filename: str,
        content_type: str,
        size_bytes: int,
        title: str | None = None,
        collection_id: uuid.UUID | None = None,
    ) -> DocumentUploadUrlResponse:
        validated = validate_upload_declaration(
            filename=filename,
            content_type=content_type,
            size_bytes=size_bytes,
            max_upload_size_mb=self.settings.max_upload_size_mb,
        )
        self._require_collection_in_workspace(
            workspace_id=workspace_id,
            collection_id=collection_id,
        )
        # Fail fast with HTTP 503 before inserting an orphan awaiting_upload record.
        self.r2.ensure_configured()

        document_id = uuid.uuid4()
        object_key = generate_r2_object_key(
            workspace_id=workspace_id,
            document_id=document_id,
            doc_format=validated.doc_format,
        )
        doc_title = (title.strip()[:300] if title else "") or _default_title_from_filename(
            validated.sanitized_filename
        )

        doc = Document(
            id=document_id,
            workspace_id=workspace_id,
            collection_id=collection_id,
            uploaded_by=actor.id,
            title=doc_title,
            original_filename=validated.sanitized_filename,
            format=validated.doc_format,
            mime_type=validated.canonical_mime_type,
            size_bytes=validated.size_bytes,
            r2_object_key=object_key,
            upload_status=DocumentUploadStatus.AWAITING_UPLOAD,
            storage_verified=False,
            processing_status=ProcessingStatus.PENDING,
            chunk_count=0,
        )

        try:
            self.documents.add(doc)
            upload_url = self.r2.generate_presigned_put_url(
                object_key=object_key,
                content_type=validated.canonical_mime_type,
                content_length=validated.size_bytes,
                expires_in=self.settings.r2_presigned_upload_ttl_seconds,
            )
            self.audit.record(
                workspace_id=workspace_id,
                actor_user_id=actor.id,
                action="document.upload_initiated",
                resource_type="document",
                resource_id=doc.id,
                metadata={
                    "format": validated.doc_format.value,
                    "size_bytes": validated.size_bytes,
                },
            )
            self.session.commit()
            self.session.refresh(doc)
        except Exception:
            self.session.rollback()
            raise

        return DocumentUploadUrlResponse(
            document=DocumentResponse.model_validate(doc),
            upload_url=upload_url,
            method="PUT",
            required_headers={"Content-Type": validated.canonical_mime_type},
            expires_in_seconds=self.settings.r2_presigned_upload_ttl_seconds,
        )

    def confirm_upload(
        self,
        *,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
        actor: User,
        on_job_enqueued: Callable[[uuid.UUID], None] | None = None,
    ) -> DocumentResponse:
        doc = self._require_document(
            workspace_id=workspace_id,
            document_id=document_id,
            for_update=True,
        )
        if doc.upload_status == DocumentUploadStatus.UPLOADED and doc.storage_verified:
            latest = self.jobs.latest_for_document(
                workspace_id=workspace_id,
                document_id=doc.id,
            )
            return self._to_document_response(doc, latest)

        # Check object existence and actual size via HEAD BEFORE streaming its bytes.
        meta = self.r2.head_object(doc.r2_object_key)
        if meta is None:
            message = "Uploaded file was not found in storage. Please retry the upload."
            self._mark_failed_and_commit(doc, message)
            raise UnprocessableDocumentError(message, code="UPLOAD_OBJECT_MISSING")

        max_bytes = self._max_upload_bytes()
        if meta.content_length <= 0:
            self._safe_delete_untrusted_object(doc.r2_object_key)
            message = "Uploaded file is empty."
            self._mark_failed_and_commit(doc, message)
            raise UnprocessableDocumentError(message, code="FILE_EMPTY")

        if meta.content_length > max_bytes:
            self._safe_delete_untrusted_object(doc.r2_object_key)
            message = (
                f"Uploaded object exceeds the maximum allowed size of "
                f"{self.settings.max_upload_size_mb} MB."
            )
            self._mark_failed_and_commit(doc, message)
            raise UnprocessableDocumentError(message, code="FILE_TOO_LARGE")

        stream = self.r2.open_object_stream(doc.r2_object_key)
        try:
            verified = inspect_streamed_object(
                stream,
                expected_format=doc.format,
                max_bytes=max_bytes,
            )
        except UnprocessableDocumentError as exc:
            self._safe_delete_untrusted_object(doc.r2_object_key)
            self._mark_failed_and_commit(doc, exc.message)
            raise
        finally:
            _close_stream_safely(stream)

        enqueued_job: DocumentProcessingJob | None = None
        try:
            doc.size_bytes = verified.size_bytes
            doc.sha256_checksum = verified.sha256_checksum
            doc.upload_status = DocumentUploadStatus.UPLOADED
            doc.storage_verified = True
            doc.uploaded_at = datetime.now(UTC)
            doc.last_error = None
            self.audit.record(
                workspace_id=workspace_id,
                actor_user_id=actor.id,
                action="document.uploaded",
                resource_type="document",
                resource_id=doc.id,
                metadata={
                    "format": doc.format.value,
                    "size_bytes": verified.size_bytes,
                    "sha256_checksum": verified.sha256_checksum,
                },
            )
            enqueued_job = enqueue_ingestion_job(
                self.session,
                doc=doc,
                actor_user_id=actor.id,
                settings=self.settings,
                manual_retry=False,
            )
            self.session.commit()
            self.session.refresh(doc)
        except Exception:
            self.session.rollback()
            raise

        # Only trigger background execution AFTER the DB transaction commits.
        if (
            enqueued_job is not None
            and enqueued_job.status == ProcessingStatus.PENDING
            and on_job_enqueued is not None
        ):
            on_job_enqueued(enqueued_job.id)

        return self._to_document_response(doc, enqueued_job)

    def get_document_status(
        self,
        *,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
    ) -> DocumentStatusResponse:
        doc = self._require_document(workspace_id=workspace_id, document_id=document_id)
        latest = self.jobs.latest_for_document(
            workspace_id=workspace_id,
            document_id=doc.id,
        )
        return self._to_status_response(doc, latest)

    def retry_ingestion(
        self,
        *,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
        actor: User,
        on_job_enqueued: Callable[[uuid.UUID], None] | None = None,
    ) -> DocumentStatusResponse:
        doc = self._require_document(
            workspace_id=workspace_id,
            document_id=document_id,
            for_update=True,
        )
        try:
            new_job = enqueue_ingestion_job(
                self.session,
                doc=doc,
                actor_user_id=actor.id,
                settings=self.settings,
                manual_retry=True,
            )
            self.session.commit()
            self.session.refresh(doc)
        except Exception:
            self.session.rollback()
            raise

        if new_job is not None and on_job_enqueued is not None:
            on_job_enqueued(new_job.id)
        return self._to_status_response(doc, new_job)

    def list_documents(
        self,
        *,
        workspace_id: uuid.UUID,
        collection_id: uuid.UUID | None = None,
        doc_format: DocumentFormat | None = None,
        upload_status: DocumentUploadStatus | None = None,
        processing_status: ProcessingStatus | None = None,
        q: str | None = None,
        sort: str = "recent",
        limit: int = 50,
        offset: int = 0,
    ) -> list[DocumentResponse]:
        rows = self.documents.list_filtered(
            workspace_id=workspace_id,
            collection_id=collection_id,
            doc_format=doc_format,
            upload_status=upload_status,
            processing_status=processing_status,
            q=q,
            sort=sort,
            limit=limit,
            offset=offset,
        )
        latest_by_doc = self.jobs.latest_for_documents(
            workspace_id=workspace_id,
            document_ids=[row.id for row in rows],
        )
        return [self._to_document_response(row, latest_by_doc.get(row.id)) for row in rows]

    def get_document(
        self,
        *,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
    ) -> DocumentResponse:
        doc = self._require_document(workspace_id=workspace_id, document_id=document_id)
        latest = self.jobs.latest_for_document(
            workspace_id=workspace_id,
            document_id=doc.id,
        )
        return self._to_document_response(doc, latest)

    def get_download_url(
        self,
        *,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
    ) -> DocumentDownloadUrlResponse:
        doc = self._require_document(workspace_id=workspace_id, document_id=document_id)
        if not doc.storage_verified or doc.upload_status != DocumentUploadStatus.UPLOADED:
            raise ConflictError(
                "This document has not completed upload verification yet.",
                code="DOCUMENT_NOT_VERIFIED",
            )
        ttl = self.settings.r2_presigned_url_ttl_seconds
        url = self.r2.generate_presigned_get_url(
            object_key=doc.r2_object_key,
            filename=doc.original_filename,
            content_type=doc.mime_type,
            expires_in=ttl,
        )
        return DocumentDownloadUrlResponse(
            document_id=doc.id,
            download_url=url,
            filename=doc.original_filename,
            expires_in_seconds=ttl,
        )

    def update_document(
        self,
        *,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
        actor: User,
        title: str | None = None,
        collection_id: uuid.UUID | None = None,
        update_collection: bool = False,
    ) -> DocumentResponse:
        doc = self._require_document(
            workspace_id=workspace_id,
            document_id=document_id,
            for_update=True,
        )
        if update_collection:
            self._require_collection_in_workspace(
                workspace_id=workspace_id,
                collection_id=collection_id,
            )
            doc.collection_id = collection_id
        if title is not None:
            doc.title = title

        try:
            self.audit.record(
                workspace_id=workspace_id,
                actor_user_id=actor.id,
                action="document.updated",
                resource_type="document",
                resource_id=doc.id,
                metadata={
                    "title_updated": title is not None,
                    "collection_updated": update_collection,
                },
            )
            self.session.commit()
            self.session.refresh(doc)
        except Exception:
            self.session.rollback()
            raise

        return DocumentResponse.model_validate(doc)

    def retry_upload(
        self,
        *,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
        actor: User,
    ) -> DocumentUploadUrlResponse:
        doc = self._require_document(
            workspace_id=workspace_id,
            document_id=document_id,
            for_update=True,
        )
        if doc.upload_status == DocumentUploadStatus.UPLOADED and doc.storage_verified:
            raise ConflictError(
                "This document is already uploaded and verified.",
                code="DOCUMENT_ALREADY_UPLOADED",
            )
        if doc.size_bytes <= 0 or doc.size_bytes > self._max_upload_bytes():
            raise UnprocessableDocumentError(
                f"File exceeds the maximum allowed size of {self.settings.max_upload_size_mb} MB.",
                code="FILE_TOO_LARGE",
            )

        self.r2.ensure_configured()
        old_key = doc.r2_object_key
        new_key = generate_r2_object_key(
            workspace_id=workspace_id,
            document_id=doc.id,
            doc_format=doc.format,
        )
        upload_url = self.r2.generate_presigned_put_url(
            object_key=new_key,
            content_type=doc.mime_type,
            content_length=doc.size_bytes,
            expires_in=self.settings.r2_presigned_upload_ttl_seconds,
        )

        outbox_id: uuid.UUID | None = None
        try:
            doc.r2_object_key = new_key
            doc.upload_status = DocumentUploadStatus.AWAITING_UPLOAD
            doc.storage_verified = False
            doc.sha256_checksum = None
            doc.uploaded_at = None
            doc.last_error = None
            self.audit.record(
                workspace_id=workspace_id,
                actor_user_id=actor.id,
                action="document.upload_retried",
                resource_type="document",
                resource_id=doc.id,
                metadata={"format": doc.format.value},
            )
            if old_key and old_key != new_key:
                outbox_id = self.outbox.enqueue_object_deletion(
                    workspace_id=workspace_id,
                    document_id=doc.id,
                    object_key=old_key,
                    reason="upload_retry_superseded",
                    max_attempts=self.settings.r2_outbox_max_attempts,
                )
            self.session.commit()
            self.session.refresh(doc)
        except Exception:
            self.session.rollback()
            raise

        # Snapshot response fields before post-commit outbox fast path mutates session state.
        doc_response = DocumentResponse.model_validate(doc)
        doc_mime_type = doc.mime_type

        if outbox_id is not None and old_key:
            self._run_outbox_fast_path(outbox_id=outbox_id, object_key=old_key)

        return DocumentUploadUrlResponse(
            document=doc_response,
            upload_url=upload_url,
            method="PUT",
            required_headers={"Content-Type": doc_mime_type},
            expires_in_seconds=self.settings.r2_presigned_upload_ttl_seconds,
        )

    def _run_outbox_fast_path(self, *, outbox_id: uuid.UUID, object_key: str) -> str:
        """Attempt immediate fenced R2 deletion post-commit with zero DB row locks held.

        Any failure safely defers cleanup to the durable background outbox sweeper
        without turning an already-committed metadata deletion into an HTTP error.
        """
        key_sha256 = hash_object_key(object_key)
        try:
            claim = self.outbox.claim_by_id(
                outbox_id=outbox_id,
                lease_seconds=self.settings.r2_outbox_lease_seconds,
            )
            self.session.commit()
        except Exception as exc:
            self.session.rollback()
            logger.warning(
                "event=r2.outbox.fast_path_deferred id=%s object_key_sha256=%s error_type=%s",
                outbox_id,
                key_sha256,
                type(exc).__name__,
            )
            return "deferred"

        if claim is None:
            return "skipped"

        try:
            removed = self.r2.delete_object(claim.object_key)
        except Exception as exc:
            err_code = sanitize_error_code(exc)
            retryable = err_code != "INVALID_OBJECT_KEY"
            delay = compute_retry_backoff_seconds(
                attempt=claim.attempts + 1,
                base_seconds=self.settings.r2_outbox_backoff_base_seconds,
                max_seconds=self.settings.r2_outbox_backoff_max_seconds,
            )
            try:
                outcome = self.outbox.mark_failure_fenced(
                    claim,
                    error_code=err_code,
                    retryable=retryable,
                    retry_delay_seconds=delay,
                )
                self.session.commit()
            except Exception as db_exc:
                self.session.rollback()
                logger.warning(
                    "event=r2.outbox.fast_path_deferred id=%s object_key_sha256=%s error_type=%s",
                    claim.id,
                    claim.object_key_sha256,
                    type(db_exc).__name__,
                )
                return "deferred"

            if outcome is None:
                logger.warning(
                    "event=r2.outbox.lease_lost id=%s object_key_sha256=%s gen=%s",
                    claim.id,
                    claim.object_key_sha256,
                    claim.lease_generation,
                )
                return "lease_lost"
            if outcome == "failed_terminal":
                logger.error(
                    "event=r2.outbox.failed_terminal id=%s object_key_sha256=%s "
                    "attempts=%s error_code=%s",
                    claim.id,
                    claim.object_key_sha256,
                    claim.attempts + 1,
                    err_code,
                )
                return "failed_terminal"
            logger.warning(
                "event=r2.outbox.retry_scheduled id=%s object_key_sha256=%s "
                "attempts=%s delay_s=%.2f error_code=%s",
                claim.id,
                claim.object_key_sha256,
                claim.attempts + 1,
                delay,
                err_code,
            )
            return "retried"

        try:
            updated = self.outbox.mark_completed_fenced(claim)
            self.session.commit()
        except Exception as db_exc:
            self.session.rollback()
            logger.warning(
                "event=r2.outbox.fast_path_deferred id=%s object_key_sha256=%s error_type=%s",
                claim.id,
                claim.object_key_sha256,
                type(db_exc).__name__,
            )
            return "deferred"

        if not updated:
            logger.warning(
                "event=r2.outbox.lease_lost id=%s object_key_sha256=%s gen=%s",
                claim.id,
                claim.object_key_sha256,
                claim.lease_generation,
            )
            return "lease_lost"
        return "completed" if removed else "already_missing"

    def delete_document(
        self,
        *,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
        actor: User,
        actor_role: WorkspaceRole,
    ) -> None:
        # Phase A: Short locked DB transaction preserving workspace -> document -> job order.
        # Metadata deletion, audit logging, and outbox enqueue commit atomically with zero
        # external network I/O while holding PostgreSQL row locks.
        outbox_id: uuid.UUID | None = None
        r2_object_key: str | None = None
        try:
            if WorkspaceRepository(self.session).get_by_id_for_update(workspace_id) is None:
                raise ResourceNotFoundError("Workspace was not found.")
            doc = self._require_document(
                workspace_id=workspace_id,
                document_id=document_id,
                for_update=True,
            )
            is_owner = actor_role == WorkspaceRole.OWNER
            is_uploading_editor = (
                actor_role == WorkspaceRole.EDITOR
                and doc.uploaded_by is not None
                and doc.uploaded_by == actor.id
            )
            if not (is_owner or is_uploading_editor):
                raise ForbiddenWorkspaceError(
                    "Only workspace owners or the uploading editor may delete this document."
                )

            # Lock any active ingestion job after document to preserve workspace->document->job.
            self.jobs.get_active_for_document(
                workspace_id=workspace_id,
                document_id=doc.id,
                for_update=True,
            )

            # Step 1: Capture affected edge IDs BEFORE document deletion cascades provenance.
            affected_edge_ids = capture_affected_edge_ids(
                self.session,
                workspace_id=workspace_id,
                document_id=doc.id,
            )
            doc_id = doc.id
            doc_format = doc.format.value
            doc_filename = doc.original_filename
            r2_object_key = doc.r2_object_key

            # Step 2: Delete document and flush cascades (chunks -> mentions/evidence, anchor).
            self.documents.delete(doc)
            self.session.flush()

            # Steps 3-5: Delete empty verified edges, recalculate surviving, prune orphans.
            cleanup = run_post_provenance_cleanup(
                self.session,
                workspace_id=workspace_id,
                affected_edge_ids=affected_edge_ids,
            )

            # Step 6: Record metadata-only audit event atomically.
            self.audit.record(
                workspace_id=workspace_id,
                actor_user_id=actor.id,
                action="document.deleted",
                resource_type="document",
                resource_id=doc_id,
                metadata={
                    "format": doc_format,
                    "original_filename": doc_filename,
                    "graph_edges_removed": cleanup.edges_removed,
                    "graph_edges_recalculated": cleanup.edges_recalculated,
                    "graph_nodes_removed": cleanup.nodes_removed,
                },
            )
            # Step 7: Enqueue durable R2 orphan deletion in the same DB transaction.
            if r2_object_key:
                outbox_id = self.outbox.enqueue_object_deletion(
                    workspace_id=workspace_id,
                    document_id=doc_id,
                    object_key=r2_object_key,
                    reason="document_deleted",
                    max_attempts=self.settings.r2_outbox_max_attempts,
                )
            self.session.commit()
        except Exception:
            self.session.rollback()
            raise

        # Phase B: Post-commit fenced fast path outside all DB row locks.
        # If the DB transaction rolled back, no outbox row exists and R2 delete never runs.
        if outbox_id is not None and r2_object_key:
            self._run_outbox_fast_path(outbox_id=outbox_id, object_key=r2_object_key)

    def cleanup_stale_uploads(
        self,
        *,
        workspace_id: uuid.UUID,
        actor: User,
        actor_role: WorkspaceRole,
    ) -> StaleCleanupResponse:
        if actor_role != WorkspaceRole.OWNER:
            raise ForbiddenWorkspaceError("Only workspace owners may clean up stale uploads.")

        self.r2.ensure_configured()
        cutoff = datetime.now(UTC) - timedelta(hours=self.settings.r2_stale_upload_ttl_hours)
        stale_docs = list(
            self.documents.list_stale_awaiting_uploads(
                workspace_id=workspace_id,
                cutoff=cutoff,
            )
        )
        deleted_ids: list[uuid.UUID] = []
        r2_deleted = 0

        for candidate in stale_docs:
            object_key: str | None = None
            outbox_id: uuid.UUID | None = None
            doc_id = candidate.id
            try:
                if WorkspaceRepository(self.session).get_by_id_for_update(workspace_id) is None:
                    self.session.rollback()
                    break
                locked = self.documents.get_by_id_for_update(
                    document_id=doc_id,
                    workspace_id=workspace_id,
                )
                if (
                    locked is None
                    or locked.upload_status != DocumentUploadStatus.AWAITING_UPLOAD
                    or locked.created_at >= cutoff
                ):
                    self.session.rollback()
                    continue
                self.jobs.get_active_for_document(
                    workspace_id=workspace_id,
                    document_id=locked.id,
                    for_update=True,
                )
                object_key = locked.r2_object_key
                self.documents.delete(locked)
                self.audit.record(
                    workspace_id=workspace_id,
                    actor_user_id=actor.id,
                    action="document.stale_cleanup_item",
                    resource_type="document",
                    resource_id=doc_id,
                    metadata={"format": locked.format.value},
                )
                if object_key:
                    outbox_id = self.outbox.enqueue_object_deletion(
                        workspace_id=workspace_id,
                        document_id=doc_id,
                        object_key=object_key,
                        reason="stale_upload_cleanup",
                        max_attempts=self.settings.r2_outbox_max_attempts,
                    )
                self.session.commit()
            except Exception:
                self.session.rollback()
                raise

            deleted_ids.append(doc_id)
            if outbox_id is not None and object_key:
                outcome = self._run_outbox_fast_path(outbox_id=outbox_id, object_key=object_key)
                if outcome == "completed":
                    r2_deleted += 1

        return StaleCleanupResponse(
            deleted_count=len(deleted_ids),
            r2_objects_deleted=r2_deleted,
            deleted_document_ids=deleted_ids,
        )
