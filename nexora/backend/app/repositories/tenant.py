"""Concrete tenant-isolated repositories enforcing workspace_id filtering in SQL."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, delete, exists, func, or_, select, update
from sqlalchemy.orm import Session

from app.models.chat import Conversation, Message, MessageSource
from app.models.enums import ChatMode, DocumentFormat, DocumentUploadStatus, ProcessingStatus
from app.models.knowledge import (
    Collection,
    Document,
    DocumentChunk,
    DocumentProcessingJob,
    DocumentTag,
    Tag,
)
from app.repositories.base import WorkspaceScopedRepository

ACTIVE_PROCESSING_STATUSES: tuple[ProcessingStatus, ...] = (
    ProcessingStatus.PENDING,
    ProcessingStatus.EXTRACTING,
    ProcessingStatus.EMBEDDING,
)


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class CollectionRepository(WorkspaceScopedRepository[Collection]):
    """Workspace-scoped collection queries with document counts and row locking."""

    def __init__(self, session: Session) -> None:
        super().__init__(session, Collection)

    def exists_in_workspace(
        self,
        *,
        collection_id: uuid.UUID,
        workspace_id: uuid.UUID,
    ) -> bool:
        stmt = select(Collection.id).where(
            Collection.id == collection_id,
            Collection.workspace_id == workspace_id,
        )
        return self.session.execute(stmt).scalar_one_or_none() is not None

    def get_by_id_for_update(
        self,
        *,
        collection_id: uuid.UUID,
        workspace_id: uuid.UUID,
    ) -> Collection | None:
        stmt = (
            select(Collection)
            .where(
                Collection.id == collection_id,
                Collection.workspace_id == workspace_id,
            )
            .with_for_update()
        )
        return self.session.execute(stmt).scalar_one_or_none()

    def get_by_name_in_workspace(
        self,
        *,
        workspace_id: uuid.UUID,
        name: str,
        exclude_id: uuid.UUID | None = None,
    ) -> Collection | None:
        stmt = select(Collection).where(
            Collection.workspace_id == workspace_id,
            func.lower(Collection.name) == name.strip().lower(),
        )
        if exclude_id is not None:
            stmt = stmt.where(Collection.id != exclude_id)
        return self.session.execute(stmt).scalar_one_or_none()

    def list_with_document_counts(
        self,
        *,
        workspace_id: uuid.UUID,
        limit: int = 50,
        offset: int = 0,
    ) -> list[tuple[Collection, int]]:
        doc_count = (
            select(func.count(Document.id))
            .where(
                Document.collection_id == Collection.id,
                Document.workspace_id == workspace_id,
            )
            .correlate(Collection)
            .scalar_subquery()
        )
        stmt = (
            select(Collection, doc_count.label("document_count"))
            .where(Collection.workspace_id == workspace_id)
            .order_by(func.lower(Collection.name).asc(), Collection.created_at.asc())
            .offset(offset)
            .limit(limit)
        )
        rows = self.session.execute(stmt).all()
        return [(row[0], int(row[1] or 0)) for row in rows]

    def get_with_document_count(
        self,
        *,
        workspace_id: uuid.UUID,
        collection_id: uuid.UUID,
    ) -> tuple[Collection, int] | None:
        doc_count = (
            select(func.count(Document.id))
            .where(
                Document.collection_id == Collection.id,
                Document.workspace_id == workspace_id,
            )
            .correlate(Collection)
            .scalar_subquery()
        )
        stmt = select(Collection, doc_count.label("document_count")).where(
            Collection.id == collection_id,
            Collection.workspace_id == workspace_id,
        )
        row = self.session.execute(stmt).first()
        if row is None:
            return None
        return (row[0], int(row[1] or 0))


class TagRepository(WorkspaceScopedRepository[Tag]):
    """Read-only workspace-scoped tag queries powering Smart Search tag filters."""

    def __init__(self, session: Session) -> None:
        super().__init__(session, Tag)

    def list_in_workspace(
        self,
        *,
        workspace_id: uuid.UUID,
        limit: int = 100,
        offset: int = 0,
    ) -> Sequence[Tag]:
        stmt = (
            select(Tag)
            .where(Tag.workspace_id == workspace_id)
            .order_by(func.lower(Tag.name).asc(), Tag.created_at.asc())
            .offset(offset)
            .limit(limit)
        )
        return self.session.execute(stmt).scalars().all()


class DocumentRepository(WorkspaceScopedRepository[Document]):
    """Workspace-scoped document queries for library filtering, locking, and cleanup."""

    def __init__(self, session: Session) -> None:
        super().__init__(session, Document)

    def list_filtered(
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
    ) -> Sequence[Document]:
        stmt = select(Document).where(Document.workspace_id == workspace_id)
        if collection_id is not None:
            stmt = stmt.where(Document.collection_id == collection_id)
        if doc_format is not None:
            stmt = stmt.where(Document.format == doc_format)
        if upload_status is not None:
            stmt = stmt.where(Document.upload_status == upload_status)
        if processing_status is not None:
            stmt = stmt.where(Document.processing_status == processing_status)
        if q:
            pattern = f"%{_escape_like(q.strip())}%"
            stmt = stmt.where(Document.title.ilike(pattern, escape="\\"))

        if sort == "title":
            stmt = stmt.order_by(Document.title.asc(), Document.created_at.desc())
        elif sort == "size":
            stmt = stmt.order_by(Document.size_bytes.desc(), Document.created_at.desc())
        else:
            stmt = stmt.order_by(Document.created_at.desc())

        stmt = stmt.offset(offset).limit(limit)
        return self.session.execute(stmt).scalars().all()

    def get_by_id_for_update(
        self,
        *,
        document_id: uuid.UUID,
        workspace_id: uuid.UUID,
    ) -> Document | None:
        stmt = (
            select(Document)
            .where(
                Document.id == document_id,
                Document.workspace_id == workspace_id,
            )
            .with_for_update()
        )
        return self.session.execute(stmt).scalar_one_or_none()

    def list_stale_awaiting_uploads(
        self,
        *,
        workspace_id: uuid.UUID,
        cutoff: datetime,
        limit: int = 200,
    ) -> Sequence[Document]:
        stmt = (
            select(Document)
            .where(
                Document.workspace_id == workspace_id,
                Document.upload_status == DocumentUploadStatus.AWAITING_UPLOAD,
                Document.created_at < cutoff,
            )
            .order_by(Document.created_at.asc())
            .limit(limit)
        )
        return self.session.execute(stmt).scalars().all()


class ChunkRepository(WorkspaceScopedRepository[DocumentChunk]):
    """Tenant-scoped vector and keyword retrieval repository for RAG and hybrid search.

    Always joins ``documents`` and applies ``workspace_id`` (on both chunks and documents),
    ``upload_status='uploaded'``, ``storage_verified=true``, ``processing_status='indexed'``,
    and optional collection/document/format/tag constraints BEFORE ranking results so
    cross-workspace or unverified chunks can never enter candidate pools or leak.
    """

    def __init__(self, session: Session) -> None:
        super().__init__(session, DocumentChunk)

    def replace_for_document(
        self,
        *,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
        chunks: Sequence[DocumentChunk],
    ) -> None:
        """Atomically replace all chunks for a document within the active transaction."""
        self.session.execute(
            delete(DocumentChunk).where(
                DocumentChunk.workspace_id == workspace_id,
                DocumentChunk.document_id == document_id,
            )
        )
        if chunks:
            self.session.add_all(chunks)
        self.session.flush()

    def apply_document_access_filters(
        self,
        stmt: Any,
        *,
        workspace_id: uuid.UUID,
        collection_id: uuid.UUID | None = None,
        document_ids: Sequence[uuid.UUID] | None = None,
        doc_format: DocumentFormat | None = None,
        tag_ids: Sequence[uuid.UUID] | None = None,
    ) -> Any:
        """Enforce tenant isolation, verified/indexed status, and scope filters on Document."""
        stmt = stmt.where(
            Document.workspace_id == workspace_id,
            Document.upload_status == DocumentUploadStatus.UPLOADED,
            Document.storage_verified.is_(True),
            Document.processing_status == ProcessingStatus.INDEXED,
        )
        if collection_id is not None:
            stmt = stmt.where(Document.collection_id == collection_id)
        if document_ids:
            stmt = stmt.where(Document.id.in_(list(document_ids)))
        if doc_format is not None:
            stmt = stmt.where(Document.format == doc_format)
        if tag_ids:
            tag_match = (
                select(1)
                .select_from(DocumentTag)
                .join(Tag, Tag.id == DocumentTag.tag_id)
                .where(
                    DocumentTag.document_id == Document.id,
                    Tag.workspace_id == workspace_id,
                    DocumentTag.tag_id.in_(list(tag_ids)),
                )
            )
            stmt = stmt.where(exists(tag_match))
        return stmt

    def apply_chunk_access_filters(
        self,
        stmt: Any,
        *,
        workspace_id: uuid.UUID,
        collection_id: uuid.UUID | None = None,
        document_ids: Sequence[uuid.UUID] | None = None,
        doc_format: DocumentFormat | None = None,
        tag_ids: Sequence[uuid.UUID] | None = None,
        require_embedding: bool = False,
    ) -> Any:
        """Enforce tenant isolation, verified/indexed status, and scope filters on chunks."""
        stmt = stmt.join(Document, Document.id == DocumentChunk.document_id).where(
            DocumentChunk.workspace_id == workspace_id,
        )
        stmt = self.apply_document_access_filters(
            stmt,
            workspace_id=workspace_id,
            collection_id=collection_id,
            document_ids=document_ids,
            doc_format=doc_format,
            tag_ids=tag_ids,
        )
        if require_embedding:
            stmt = stmt.where(DocumentChunk.embedding.is_not(None))
        return stmt

    def _apply_chunk_access_filters(
        self,
        stmt: Any,
        *,
        workspace_id: uuid.UUID,
        collection_id: uuid.UUID | None = None,
        document_ids: Sequence[uuid.UUID] | None = None,
        doc_format: DocumentFormat | None = None,
        tag_ids: Sequence[uuid.UUID] | None = None,
    ) -> Any:
        """Backward-compatible wrapper delegating to ``apply_chunk_access_filters``."""
        return self.apply_chunk_access_filters(
            stmt,
            workspace_id=workspace_id,
            collection_id=collection_id,
            document_ids=document_ids,
            doc_format=doc_format,
            tag_ids=tag_ids,
        )

    def build_similarity_query(
        self,
        *,
        workspace_id: uuid.UUID,
        query_embedding: list[float],
        limit: int = 6,
        offset: int = 0,
        min_similarity: float | None = None,
        collection_id: uuid.UUID | None = None,
        document_ids: Sequence[uuid.UUID] | None = None,
        doc_format: DocumentFormat | None = None,
        tag_ids: Sequence[uuid.UUID] | None = None,
    ):
        distance = DocumentChunk.embedding.cosine_distance(query_embedding).label("distance")
        stmt = select(DocumentChunk, Document, distance)
        stmt = self._apply_chunk_access_filters(
            stmt,
            workspace_id=workspace_id,
            collection_id=collection_id,
            document_ids=document_ids,
            doc_format=doc_format,
            tag_ids=tag_ids,
        )
        stmt = stmt.where(DocumentChunk.embedding.is_not(None))
        if min_similarity is not None:
            # L2-normalized cosine similarity = 1 - cosine_distance; apply strictly pre-rank.
            max_distance = max(0.0, min(2.0, 1.0 - float(min_similarity)))
            stmt = stmt.where(distance <= max_distance)
        return stmt.order_by(distance.asc(), DocumentChunk.id.asc()).offset(offset).limit(limit)

    def build_keyword_query(
        self,
        *,
        workspace_id: uuid.UUID,
        search_text: str,
        limit: int = 10,
        offset: int = 0,
        collection_id: uuid.UUID | None = None,
        document_ids: Sequence[uuid.UUID] | None = None,
        doc_format: DocumentFormat | None = None,
        tag_ids: Sequence[uuid.UUID] | None = None,
    ):
        ts_query = func.websearch_to_tsquery("english", search_text)
        # normalization=32 divides rank by (rank + 1), yielding bounded [0.0, 1.0) provenance.
        rank = func.ts_rank_cd(DocumentChunk.search_vector, ts_query, 32).label("rank")
        stmt = select(DocumentChunk, Document, rank)
        stmt = self._apply_chunk_access_filters(
            stmt,
            workspace_id=workspace_id,
            collection_id=collection_id,
            document_ids=document_ids,
            doc_format=doc_format,
            tag_ids=tag_ids,
        )
        stmt = stmt.where(
            DocumentChunk.search_vector.is_not(None),
            DocumentChunk.search_vector.op("@@")(ts_query),
        )
        return stmt.order_by(rank.desc(), DocumentChunk.id.asc()).offset(offset).limit(limit)

    def search_semantic(
        self,
        *,
        workspace_id: uuid.UUID,
        query_embedding: list[float],
        limit: int = 6,
        offset: int = 0,
        min_similarity: float | None = None,
        collection_id: uuid.UUID | None = None,
        document_ids: Sequence[uuid.UUID] | None = None,
        doc_format: DocumentFormat | None = None,
        tag_ids: Sequence[uuid.UUID] | None = None,
    ) -> list[tuple[DocumentChunk, Document, float]]:
        stmt = self.build_similarity_query(
            workspace_id=workspace_id,
            query_embedding=query_embedding,
            limit=limit,
            offset=offset,
            min_similarity=min_similarity,
            collection_id=collection_id,
            document_ids=document_ids,
            doc_format=doc_format,
            tag_ids=tag_ids,
        )
        rows = self.session.execute(stmt).all()
        return [(row[0], row[1], float(row[2])) for row in rows]

    def search_keyword(
        self,
        *,
        workspace_id: uuid.UUID,
        search_text: str,
        limit: int = 10,
        offset: int = 0,
        collection_id: uuid.UUID | None = None,
        document_ids: Sequence[uuid.UUID] | None = None,
        doc_format: DocumentFormat | None = None,
        tag_ids: Sequence[uuid.UUID] | None = None,
    ) -> list[tuple[DocumentChunk, Document, float]]:
        stmt = self.build_keyword_query(
            workspace_id=workspace_id,
            search_text=search_text,
            limit=limit,
            offset=offset,
            collection_id=collection_id,
            document_ids=document_ids,
            doc_format=doc_format,
            tag_ids=tag_ids,
        )
        rows = self.session.execute(stmt).all()
        return [(row[0], row[1], float(row[2])) for row in rows]

    def list_for_document(
        self,
        *,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
        limit: int = 1500,
    ) -> list[tuple[DocumentChunk, Document]]:
        """Load ordered, verified, indexed chunks strictly scoped to one authorized document."""
        stmt = select(DocumentChunk, Document)
        stmt = self._apply_chunk_access_filters(
            stmt,
            workspace_id=workspace_id,
            document_ids=[document_id],
        )
        stmt = stmt.order_by(DocumentChunk.chunk_index.asc(), DocumentChunk.id.asc()).limit(limit)
        rows = self.session.execute(stmt).all()
        return [(row[0], row[1]) for row in rows]


class ConversationRepository(WorkspaceScopedRepository[Conversation]):
    """Workspace- and user-scoped conversation queries isolating knowledge vs general chats."""

    def __init__(self, session: Session) -> None:
        super().__init__(session, Conversation)

    def list_for_user(
        self,
        *,
        workspace_id: uuid.UUID,
        user_id: uuid.UUID,
        mode: ChatMode | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Sequence[Conversation]:
        stmt = select(Conversation).where(
            Conversation.workspace_id == workspace_id,
            Conversation.user_id == user_id,
        )
        if mode is not None:
            stmt = stmt.where(Conversation.mode == mode)
        stmt = (
            stmt.order_by(Conversation.updated_at.desc(), Conversation.id.desc())
            .offset(offset)
            .limit(limit)
        )
        return self.session.execute(stmt).scalars().all()

    def get_owned_in_workspace(
        self,
        *,
        conversation_id: uuid.UUID,
        workspace_id: uuid.UUID,
        user_id: uuid.UUID,
        for_update: bool = False,
    ) -> Conversation | None:
        stmt = select(Conversation).where(
            Conversation.id == conversation_id,
            Conversation.workspace_id == workspace_id,
            Conversation.user_id == user_id,
        )
        if for_update:
            stmt = stmt.with_for_update()
        return self.session.execute(stmt).scalar_one_or_none()

    def list_messages_for_conversation(
        self,
        *,
        conversation_id: uuid.UUID,
        workspace_id: uuid.UUID,
    ) -> Sequence[Message]:
        stmt = (
            select(Message)
            .where(
                Message.conversation_id == conversation_id,
                Message.workspace_id == workspace_id,
            )
            .order_by(Message.created_at.asc(), Message.id.asc())
        )
        return self.session.execute(stmt).scalars().all()

    def list_recent_messages_for_context(
        self,
        *,
        conversation_id: uuid.UUID,
        workspace_id: uuid.UUID,
        max_messages: int,
    ) -> list[Message]:
        if max_messages <= 0:
            return []
        stmt = (
            select(Message)
            .where(
                Message.conversation_id == conversation_id,
                Message.workspace_id == workspace_id,
            )
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(max_messages)
        )
        rows = list(self.session.execute(stmt).scalars().all())
        rows.reverse()
        return rows

    def list_sources_for_messages(
        self,
        *,
        message_ids: Sequence[uuid.UUID],
        workspace_id: uuid.UUID,
    ) -> dict[uuid.UUID, list[MessageSource]]:
        if not message_ids:
            return {}
        stmt = (
            select(MessageSource)
            .where(
                MessageSource.message_id.in_(list(message_ids)),
                MessageSource.workspace_id == workspace_id,
            )
            .order_by(MessageSource.created_at.asc(), MessageSource.id.asc())
        )
        grouped: dict[uuid.UUID, list[MessageSource]] = {}
        for source in self.session.execute(stmt).scalars().all():
            grouped.setdefault(source.message_id, []).append(source)
        return grouped

    def add_message(self, message: Message) -> Message:
        self.session.add(message)
        self.session.flush()
        return message

    def add_sources(self, sources: Sequence[MessageSource]) -> None:
        if not sources:
            return
        self.session.add_all(list(sources))
        self.session.flush()


class ProcessingJobRepository(WorkspaceScopedRepository[DocumentProcessingJob]):
    """Durable job repository with SKIP LOCKED claiming and fenced lease updates."""

    def __init__(self, session: Session) -> None:
        super().__init__(session, DocumentProcessingJob)

    def latest_for_document(
        self,
        *,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
    ) -> DocumentProcessingJob | None:
        stmt = (
            select(DocumentProcessingJob)
            .where(
                DocumentProcessingJob.workspace_id == workspace_id,
                DocumentProcessingJob.document_id == document_id,
            )
            .order_by(DocumentProcessingJob.created_at.desc())
            .limit(1)
        )
        return self.session.execute(stmt).scalar_one_or_none()

    def latest_for_documents(
        self,
        *,
        workspace_id: uuid.UUID,
        document_ids: Sequence[uuid.UUID],
    ) -> dict[uuid.UUID, DocumentProcessingJob]:
        if not document_ids:
            return {}
        stmt = (
            select(DocumentProcessingJob)
            .where(
                DocumentProcessingJob.workspace_id == workspace_id,
                DocumentProcessingJob.document_id.in_(document_ids),
            )
            .order_by(
                DocumentProcessingJob.document_id.asc(),
                DocumentProcessingJob.created_at.desc(),
            )
        )
        latest: dict[uuid.UUID, DocumentProcessingJob] = {}
        for job in self.session.execute(stmt).scalars().all():
            latest.setdefault(job.document_id, job)
        return latest

    def get_active_for_document(
        self,
        *,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
        for_update: bool = False,
    ) -> DocumentProcessingJob | None:
        stmt = select(DocumentProcessingJob).where(
            DocumentProcessingJob.workspace_id == workspace_id,
            DocumentProcessingJob.document_id == document_id,
            DocumentProcessingJob.status.in_(ACTIVE_PROCESSING_STATUSES),
        )
        if for_update:
            stmt = stmt.with_for_update()
        return self.session.execute(stmt).scalar_one_or_none()

    def _eligible_clause(self, now: datetime):
        return or_(
            and_(
                DocumentProcessingJob.status == ProcessingStatus.PENDING,
                or_(
                    DocumentProcessingJob.next_retry_at.is_(None),
                    DocumentProcessingJob.next_retry_at <= now,
                ),
                or_(
                    DocumentProcessingJob.lease_expires_at.is_(None),
                    DocumentProcessingJob.lease_expires_at <= now,
                ),
            ),
            and_(
                DocumentProcessingJob.status.in_(
                    (ProcessingStatus.EXTRACTING, ProcessingStatus.EMBEDDING)
                ),
                DocumentProcessingJob.lease_expires_at.is_not(None),
                DocumentProcessingJob.lease_expires_at <= now,
            ),
        )

    def _assign_claim(
        self,
        job: DocumentProcessingJob,
        *,
        now: datetime,
        lease_owner: str,
        lease_seconds: int,
    ) -> None:
        job.attempt_count += 1
        job.lease_generation += 1
        job.lease_token = uuid.uuid4()
        job.lease_owner = lease_owner[:120]
        job.lease_expires_at = now + timedelta(seconds=lease_seconds)
        job.status = ProcessingStatus.EXTRACTING
        job.next_retry_at = None
        if job.started_at is None:
            job.started_at = now

    def claim_eligible_jobs(
        self,
        *,
        now: datetime,
        lease_owner: str,
        lease_seconds: int,
        batch_size: int = 10,
    ) -> tuple[list[DocumentProcessingJob], list[DocumentProcessingJob]]:
        """Atomically claim pending or expired-lease jobs using FOR UPDATE SKIP LOCKED."""
        stmt = (
            select(DocumentProcessingJob)
            .where(self._eligible_clause(now))
            .order_by(DocumentProcessingJob.created_at.asc())
            .limit(batch_size)
            .with_for_update(skip_locked=True)
        )
        rows = list(self.session.execute(stmt).scalars().all())
        claimed: list[DocumentProcessingJob] = []
        exhausted: list[DocumentProcessingJob] = []

        for job in rows:
            if job.attempt_count >= job.max_attempts:
                job.status = ProcessingStatus.FAILED
                job.lease_owner = None
                job.lease_token = None
                job.lease_expires_at = None
                job.next_retry_at = None
                job.completed_at = now
                job.last_error = (
                    "Maximum ingestion retry attempts exceeded after worker interruption."
                )
                exhausted.append(job)
                continue
            self._assign_claim(
                job,
                now=now,
                lease_owner=lease_owner,
                lease_seconds=lease_seconds,
            )
            claimed.append(job)

        self.session.flush()
        return claimed, exhausted

    def claim_specific_job(
        self,
        *,
        job_id: uuid.UUID,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
        now: datetime,
        lease_owner: str,
        lease_seconds: int,
    ) -> tuple[DocumentProcessingJob | None, bool]:
        """Claim a specific job atomically for immediate dispatch; returns (job, exhausted)."""
        stmt = (
            select(DocumentProcessingJob)
            .where(
                DocumentProcessingJob.id == job_id,
                DocumentProcessingJob.workspace_id == workspace_id,
                DocumentProcessingJob.document_id == document_id,
                self._eligible_clause(now),
            )
            .with_for_update(skip_locked=True)
        )
        job = self.session.execute(stmt).scalar_one_or_none()
        if job is None:
            return None, False
        if job.attempt_count >= job.max_attempts:
            job.status = ProcessingStatus.FAILED
            job.lease_owner = None
            job.lease_token = None
            job.lease_expires_at = None
            job.next_retry_at = None
            job.completed_at = now
            job.last_error = "Maximum ingestion retry attempts exceeded after worker interruption."
            self.session.flush()
            return job, True
        self._assign_claim(
            job,
            now=now,
            lease_owner=lease_owner,
            lease_seconds=lease_seconds,
        )
        self.session.flush()
        return job, False

    def renew_lease(
        self,
        *,
        job_id: uuid.UUID,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
        lease_token: uuid.UUID,
        lease_generation: int,
        now: datetime,
        lease_seconds: int,
    ) -> bool:
        """Extend lease TTL only if caller still holds the exact valid, unexpired fence."""
        stmt = (
            update(DocumentProcessingJob)
            .where(
                DocumentProcessingJob.id == job_id,
                DocumentProcessingJob.workspace_id == workspace_id,
                DocumentProcessingJob.document_id == document_id,
                DocumentProcessingJob.lease_token == lease_token,
                DocumentProcessingJob.lease_generation == lease_generation,
                DocumentProcessingJob.lease_expires_at.is_not(None),
                DocumentProcessingJob.lease_expires_at > now,
                DocumentProcessingJob.status.in_(
                    (ProcessingStatus.EXTRACTING, ProcessingStatus.EMBEDDING)
                ),
            )
            .values(lease_expires_at=now + timedelta(seconds=lease_seconds))
        )
        result = self.session.execute(stmt)
        return bool(result.rowcount == 1)

    def transition_stage_fenced(
        self,
        *,
        job_id: uuid.UUID,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
        lease_token: uuid.UUID,
        lease_generation: int,
        new_status: ProcessingStatus,
        now: datetime,
        lease_seconds: int,
    ) -> bool:
        """Atomically move stage (e.g., extracting -> embedding) while refreshing the lease."""
        stmt = (
            update(DocumentProcessingJob)
            .where(
                DocumentProcessingJob.id == job_id,
                DocumentProcessingJob.workspace_id == workspace_id,
                DocumentProcessingJob.document_id == document_id,
                DocumentProcessingJob.lease_token == lease_token,
                DocumentProcessingJob.lease_generation == lease_generation,
                DocumentProcessingJob.lease_expires_at.is_not(None),
                DocumentProcessingJob.lease_expires_at > now,
                DocumentProcessingJob.status.in_(
                    (ProcessingStatus.EXTRACTING, ProcessingStatus.EMBEDDING)
                ),
            )
            .values(
                status=new_status,
                lease_expires_at=now + timedelta(seconds=lease_seconds),
            )
        )
        result = self.session.execute(stmt)
        return bool(result.rowcount == 1)

    def lock_for_fenced_commit(
        self,
        *,
        job_id: uuid.UUID,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
        lease_token: uuid.UUID,
        lease_generation: int,
        now: datetime,
    ) -> DocumentProcessingJob | None:
        """Lock job row FOR UPDATE and verify active ownership, token, generation, and expiry."""
        stmt = (
            select(DocumentProcessingJob)
            .where(
                DocumentProcessingJob.id == job_id,
                DocumentProcessingJob.workspace_id == workspace_id,
                DocumentProcessingJob.document_id == document_id,
                DocumentProcessingJob.lease_token == lease_token,
                DocumentProcessingJob.lease_generation == lease_generation,
                DocumentProcessingJob.lease_expires_at.is_not(None),
                DocumentProcessingJob.lease_expires_at > now,
                DocumentProcessingJob.status.in_(
                    (ProcessingStatus.EXTRACTING, ProcessingStatus.EMBEDDING)
                ),
            )
            .with_for_update()
        )
        return self.session.execute(stmt).scalar_one_or_none()

    def release_unexecuted_claim_fenced(
        self,
        *,
        job_id: uuid.UUID,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
        lease_token: uuid.UUID,
        lease_generation: int,
        now: datetime,
    ) -> DocumentProcessingJob | None:
        """Release an unexecuted EXTRACTING claim if caller still holds the valid lease.

        Restores ``status = PENDING``, clears lease ownership/expiry fields, clears
        ``next_retry_at`` for immediate pickup by another live replica, and rolls back
        the claim-time ``attempt_count`` increment while keeping ``lease_generation``
        monotonic so stale workers remain permanently fenced out. ``started_at`` is
        intentionally preserved and represents the first claim timestamp because the
        prior value is not tracked across claim and release transactions.
        """
        stmt = (
            select(DocumentProcessingJob)
            .where(
                DocumentProcessingJob.id == job_id,
                DocumentProcessingJob.workspace_id == workspace_id,
                DocumentProcessingJob.document_id == document_id,
                DocumentProcessingJob.lease_token == lease_token,
                DocumentProcessingJob.lease_generation == lease_generation,
                DocumentProcessingJob.lease_expires_at.is_not(None),
                DocumentProcessingJob.lease_expires_at > now,
                DocumentProcessingJob.status == ProcessingStatus.EXTRACTING,
            )
            .with_for_update()
        )
        job = self.session.execute(stmt).scalar_one_or_none()
        if job is None:
            return None

        job.status = ProcessingStatus.PENDING
        job.attempt_count = max(0, job.attempt_count - 1)
        job.lease_owner = None
        job.lease_token = None
        job.lease_expires_at = None
        job.next_retry_at = None
        self.session.flush()
        return job
