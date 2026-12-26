"""Tests for Gemini Embedding 2 (1536-dim), fenced leases, recovery, and retry semantics."""

from __future__ import annotations

import math
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.core.exceptions import ConflictError
from app.models.enums import DocumentFormat, DocumentUploadStatus, ProcessingStatus
from app.models.knowledge import Document, DocumentProcessingJob
from app.schemas.documents import ProcessingJobSummary
from app.services.document_parser import IngestionError
from app.services.embedding_service import (
    GeminiEmbeddingService,
    LeaseLostError,
    classify_embedding_error,
    l2_normalize_vector,
)
from app.services.ingestion_service import (
    ClaimedJob,
    IngestionWorker,
    compute_retry_delay_seconds,
    enqueue_ingestion_job,
    to_job_summary,
)


class _FakeEmb:
    def __init__(self, values: list[float]) -> None:
        self.values = values


class _FakeEmbedResponse:
    def __init__(self, count: int, dim: int) -> None:
        self.embeddings = [_FakeEmb([1.0] * dim) for _ in range(count)]


class _FakeModels:
    def __init__(self, dim: int = 1536) -> None:
        self.dim = dim
        self.calls: list[list[str]] = []

    def embed_content(self, *, model: str, contents: list[str], config: Any) -> Any:
        del model, config
        self.calls.append(list(contents))
        return _FakeEmbedResponse(len(contents), self.dim)


class _FakeGenAiClient:
    def __init__(self, dim: int = 1536) -> None:
        self.models = _FakeModels(dim=dim)


def test_l2_normalize_vector_enforces_exact_1536_dim_and_finiteness() -> None:
    vec = l2_normalize_vector([3.0, 4.0] + [0.0] * 1534, expected_dim=1536)
    assert len(vec) == 1536
    norm = math.sqrt(sum(v * v for v in vec))
    assert math.isclose(norm, 1.0, rel_tol=1e-6)
    assert math.isclose(vec[0], 0.6, rel_tol=1e-6)
    assert math.isclose(vec[1], 0.8, rel_tol=1e-6)

    with pytest.raises(IngestionError) as dim_err:
        l2_normalize_vector([1.0, 2.0], expected_dim=1536)
    assert dim_err.value.code == "EMBEDDING_DIMENSION_MISMATCH"

    with pytest.raises(IngestionError) as nan_err:
        l2_normalize_vector([float("nan")] + [0.0] * 1535, expected_dim=1536)
    assert nan_err.value.code == "EMBEDDING_INVALID_VALUES"

    with pytest.raises(IngestionError) as zero_err:
        l2_normalize_vector([0.0] * 1536, expected_dim=1536)
    assert zero_err.value.code == "EMBEDDING_INVALID_VALUES"


def test_embedding_service_unconfigured_batching_and_lease_loss_abort() -> None:
    unconfigured = GeminiEmbeddingService(settings=Settings())
    with pytest.raises(IngestionError) as exc_info:
        unconfigured.embed_documents(["hello"])
    assert exc_info.value.code == "GEMINI_UNCONFIGURED"
    assert exc_info.value.retryable is False

    settings = Settings(
        gemini_api_key=SecretStr("test-key-real"),
        ingestion_embedding_batch_size=2,
    )
    fake = _FakeGenAiClient(dim=1536)
    svc = GeminiEmbeddingService(settings=settings, client=fake)
    vectors = svc.embed_documents(["a", "b", "c"])
    assert len(vectors) == 3
    assert len(fake.models.calls) == 2

    # Lease loss checked before embedding batch aborts immediately without calling Gemini.
    fake2 = _FakeGenAiClient(dim=1536)
    svc2 = GeminiEmbeddingService(settings=settings, client=fake2)
    with pytest.raises(LeaseLostError):
        svc2.embed_documents(["a"], should_abort=lambda: True)
    assert fake2.models.calls == []


def test_retry_delay_and_error_classification() -> None:
    err_429 = classify_embedding_error(RuntimeError("429 RESOURCE_EXHAUSTED quota"))
    assert err_429.retryable is True

    err_auth = classify_embedding_error(RuntimeError("401 UNAUTHENTICATED invalid api key"))
    assert err_auth.retryable is False

    d1 = compute_retry_delay_seconds(
        1, base_delay_seconds=10, max_delay_seconds=300, jitter_ratio=0
    )
    d2 = compute_retry_delay_seconds(
        2, base_delay_seconds=10, max_delay_seconds=300, jitter_ratio=0
    )
    d9 = compute_retry_delay_seconds(
        9, base_delay_seconds=10, max_delay_seconds=300, jitter_ratio=0
    )
    assert d1 == 10.0
    assert d2 == 20.0
    assert d9 == 300.0


def test_processing_job_summary_never_exposes_lease_token() -> None:
    now = datetime.now(UTC)
    job = DocumentProcessingJob(
        id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        status=ProcessingStatus.EXTRACTING,
        attempt_count=1,
        max_attempts=4,
        lease_token=uuid.uuid4(),
        lease_generation=2,
        lease_expires_at=now - timedelta(seconds=5),
        warnings_json=["1 image-only page(s) skipped."],
        created_at=now,
    )
    summary = to_job_summary(job, now=now)
    assert isinstance(summary, ProcessingJobSummary)
    dumped = summary.model_dump()
    assert "lease_token" not in dumped
    assert summary.is_lease_expired is True
    assert summary.warnings == ["1 image-only page(s) skipped."]


def test_enqueue_manual_retry_preserves_history_and_guards_unverified_or_active() -> None:
    now = datetime.now(UTC)
    settings = Settings(max_processing_retries=3)

    # Stub session capturing added/flushed objects without a live DB.
    added: list[Any] = []

    class _FakeSession:
        def add(self, obj: Any) -> None:
            added.append(obj)

        def flush(self) -> None:
            return None

    class _FakeJobs:
        def __init__(self, active: DocumentProcessingJob | None) -> None:
            self.active = active

        def get_active_for_document(self, **_: Any) -> DocumentProcessingJob | None:
            return self.active

        def add(self, obj: Any) -> DocumentProcessingJob:
            added.append(obj)
            return obj

    session = _FakeSession()
    doc = Document(
        id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        title="Doc",
        original_filename="doc.txt",
        format=DocumentFormat.TXT,
        mime_type="text/plain",
        size_bytes=50,
        r2_object_key="k",
        upload_status=DocumentUploadStatus.AWAITING_UPLOAD,
        storage_verified=False,
        sha256_checksum=None,
        processing_status=ProcessingStatus.PENDING,
        chunk_count=0,
    )

    with pytest.raises(ConflictError) as unverified:
        enqueue_ingestion_job(
            session,  # type: ignore[arg-type]
            doc=doc,
            actor_user_id=None,
            settings=settings,
            manual_retry=True,
            now=now,
        )
    assert unverified.value.code == "DOCUMENT_NOT_VERIFIED"

    # Once verified, an expired active job is superseded (preserved as FAILED) and a NEW job
    # is inserted with a fresh retry budget.
    doc.upload_status = DocumentUploadStatus.UPLOADED
    doc.storage_verified = True
    doc.sha256_checksum = "a" * 64
    expired_job = DocumentProcessingJob(
        id=uuid.uuid4(),
        document_id=doc.id,
        workspace_id=doc.workspace_id,
        status=ProcessingStatus.EMBEDDING,
        attempt_count=4,
        max_attempts=4,
        lease_token=uuid.uuid4(),
        lease_generation=3,
        lease_expires_at=now - timedelta(minutes=5),
    )

    import app.services.ingestion_service as ing_mod

    orig_jobs_cls = ing_mod.ProcessingJobRepository
    orig_audit_cls = ing_mod.ActivityLogRepository

    class _FakeAudit:
        def __init__(self, _s: Any) -> None:
            pass

        def record(self, **_: Any) -> None:
            pass

    ing_mod.ProcessingJobRepository = lambda _s: _FakeJobs(expired_job)  # type: ignore[assignment]
    ing_mod.ActivityLogRepository = _FakeAudit  # type: ignore[assignment]
    try:
        new_job = enqueue_ingestion_job(
            session,  # type: ignore[arg-type]
            doc=doc,
            actor_user_id=uuid.uuid4(),
            settings=settings,
            manual_retry=True,
            now=now,
        )
    finally:
        ing_mod.ProcessingJobRepository = orig_jobs_cls
        ing_mod.ActivityLogRepository = orig_audit_cls

    assert expired_job.status == ProcessingStatus.FAILED
    assert expired_job.lease_token is None
    assert expired_job.attempt_count == 4  # History preserved!
    assert new_job is not None
    assert new_job.id != expired_job.id
    assert new_job.status == ProcessingStatus.PENDING
    assert new_job.attempt_count == 0
    assert new_job.max_attempts == 4
    assert new_job.source_sha256 == "a" * 64


def test_final_commit_rejects_stale_source_sha256_without_replacing_chunks() -> None:
    now = datetime.now(UTC)
    ws_id = uuid.uuid4()
    doc_id = uuid.uuid4()
    job_id = uuid.uuid4()
    token = uuid.uuid4()

    locked_job = DocumentProcessingJob(
        id=job_id,
        document_id=doc_id,
        workspace_id=ws_id,
        status=ProcessingStatus.EMBEDDING,
        attempt_count=1,
        max_attempts=4,
        source_sha256="1" * 64,
        lease_token=token,
        lease_generation=1,
        lease_expires_at=now + timedelta(minutes=5),
    )
    # Document was replaced with a newer verified upload while worker was running!
    locked_doc = Document(
        id=doc_id,
        workspace_id=ws_id,
        title="Doc",
        original_filename="doc.txt",
        format=DocumentFormat.TXT,
        mime_type="text/plain",
        size_bytes=120,
        r2_object_key="k2",
        upload_status=DocumentUploadStatus.UPLOADED,
        storage_verified=True,
        sha256_checksum="2" * 64,
        processing_status=ProcessingStatus.EMBEDDING,
        chunk_count=0,
    )

    class _Sess:
        def __init__(self) -> None:
            self.committed = False
            self.rolled_back = False

        def commit(self) -> None:
            self.committed = True

        def rollback(self) -> None:
            self.rolled_back = True

        def close(self) -> None:
            pass

    sess = _Sess()
    replace_called = False

    import app.services.ingestion_service as ing_mod

    orig_workspaces = ing_mod.WorkspaceRepository
    orig_jobs = ing_mod.ProcessingJobRepository
    orig_docs = ing_mod.DocumentRepository
    orig_chunks = ing_mod.ChunkRepository
    lock_order: list[str] = []

    class _W:
        def __init__(self, _s: Any) -> None:
            pass

        def get_by_id_for_update(self, _workspace_id: uuid.UUID) -> object:
            lock_order.append("workspace")
            return object()

    class _J:
        def __init__(self, _s: Any) -> None:
            pass

        def lock_for_fenced_commit(self, **_: Any) -> DocumentProcessingJob:
            lock_order.append("job")
            return locked_job

    class _D:
        def __init__(self, _s: Any) -> None:
            pass

        def get_by_id_for_update(self, **_: Any) -> Document:
            lock_order.append("document")
            return locked_doc

    class _C:
        def __init__(self, _s: Any) -> None:
            pass

        def replace_for_document(self, **_: Any) -> None:
            nonlocal replace_called
            replace_called = True

    ing_mod.WorkspaceRepository = _W  # type: ignore[assignment]
    ing_mod.ProcessingJobRepository = _J  # type: ignore[assignment]
    ing_mod.DocumentRepository = _D  # type: ignore[assignment]
    ing_mod.ChunkRepository = _C  # type: ignore[assignment]
    try:
        worker = IngestionWorker(
            session_factory=lambda: sess,  # type: ignore[arg-type]
            settings=Settings(),
        )
        outcome = worker._finalize_indexed_fenced(
            ClaimedJob(
                job_id=job_id,
                workspace_id=ws_id,
                document_id=doc_id,
                lease_token=token,
                lease_generation=1,
                attempt_count=1,
                max_attempts=4,
                source_sha256="1" * 64,
            ),
            expected_sha256="1" * 64,
            drafts=[],
            vectors=[],
            warnings=[],
        )
    finally:
        ing_mod.WorkspaceRepository = orig_workspaces
        ing_mod.ProcessingJobRepository = orig_jobs
        ing_mod.DocumentRepository = orig_docs
        ing_mod.ChunkRepository = orig_chunks

    assert lock_order == ["workspace", "document", "job"]

    assert outcome == "source_changed"
    assert replace_called is False
    assert locked_job.status == ProcessingStatus.FAILED
    assert locked_job.lease_token is None
    assert sess.committed is True
