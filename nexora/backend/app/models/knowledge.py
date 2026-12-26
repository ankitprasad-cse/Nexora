"""Collections, documents, pgvector chunks, tags, and persistent processing job models."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import DocumentFormat, DocumentUploadStatus, ProcessingStatus

# Matches Gemini Embedding 2 configured with output_dimensionality=1536 (HNSW-compatible).
EMBEDDING_DIMENSIONS = 1536


class Collection(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Logical folder/group of documents inside a single workspace."""

    __tablename__ = "collections"
    __table_args__ = (
        UniqueConstraint("workspace_id", "name", name="uq_collections_ws_name"),
        CheckConstraint("length(btrim(name)) > 0", name="name_not_blank"),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    documents: Mapped[list[Document]] = relationship(back_populates="collection")


class Document(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Uploaded document metadata pointing to an original file stored in Cloudflare R2."""

    __tablename__ = "documents"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_documents_ws_id"),
        CheckConstraint("size_bytes > 0", name="size_bytes_positive"),
        CheckConstraint("chunk_count >= 0", name="chunk_count_non_negative"),
        CheckConstraint("length(btrim(title)) > 0", name="title_not_blank"),
        CheckConstraint(
            "graph_status IN ('none', 'indexed', 'stale', 'failed')",
            name="graph_status_valid",
        ),
        Index("ix_documents_ws_created", "workspace_id", "created_at"),
        Index("ix_documents_ws_status", "workspace_id", "processing_status"),
        Index(
            "ix_documents_ws_upload_status_created",
            "workspace_id",
            "upload_status",
            "created_at",
        ),
        Index("ix_documents_ws_format", "workspace_id", "format"),
        Index("ix_documents_ws_graph_status", "workspace_id", "graph_status"),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    collection_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("collections.id", ondelete="SET NULL"),
        index=True,
        nullable=True,
    )
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        index=True,
        nullable=True,
    )
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    original_filename: Mapped[str] = mapped_column(String(300), nullable=False)
    format: Mapped[DocumentFormat] = mapped_column(
        SAEnum(
            DocumentFormat,
            name="document_format",
            native_enum=True,
            values_callable=lambda enum_cls: [e.value for e in enum_cls],
        ),
        nullable=False,
    )
    mime_type: Mapped[str] = mapped_column(String(160), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    r2_object_key: Mapped[str] = mapped_column(String(512), unique=True, nullable=False)
    upload_status: Mapped[DocumentUploadStatus] = mapped_column(
        SAEnum(
            DocumentUploadStatus,
            name="document_upload_status",
            native_enum=True,
            values_callable=lambda enum_cls: [e.value for e in enum_cls],
        ),
        default=DocumentUploadStatus.AWAITING_UPLOAD,
        server_default="uploaded",
        index=True,
        nullable=False,
    )
    storage_verified: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default="false",
        nullable=False,
    )
    sha256_checksum: Mapped[str | None] = mapped_column(String(64), nullable=True)
    indexed_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    uploaded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    processing_status: Mapped[ProcessingStatus] = mapped_column(
        SAEnum(
            ProcessingStatus,
            name="processing_status",
            native_enum=True,
            values_callable=lambda enum_cls: [e.value for e in enum_cls],
        ),
        default=ProcessingStatus.PENDING,
        index=True,
        nullable=False,
    )
    chunk_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    graph_status: Mapped[str] = mapped_column(
        String(24),
        default="none",
        server_default="none",
        nullable=False,
    )
    graph_indexed_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    graph_extracted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    graph_last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    collection: Mapped[Collection | None] = relationship(back_populates="documents")
    chunks: Mapped[list[DocumentChunk]] = relationship(
        back_populates="document",
        cascade="all, delete-orphan",
    )
    processing_jobs: Mapped[list[DocumentProcessingJob]] = relationship(
        back_populates="document",
        cascade="all, delete-orphan",
    )
    document_tags: Mapped[list[DocumentTag]] = relationship(
        back_populates="document",
        cascade="all, delete-orphan",
    )


class DocumentChunk(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Extracted text chunk with 1536-dim pgvector embedding and generated tsvector."""

    __tablename__ = "document_chunks"
    __table_args__ = (
        UniqueConstraint("document_id", "chunk_index", name="uq_chunks_doc_index"),
        UniqueConstraint("workspace_id", "document_id", "id", name="uq_chunks_ws_doc_id"),
        ForeignKeyConstraint(
            ["workspace_id", "document_id"],
            ["documents.workspace_id", "documents.id"],
            ondelete="CASCADE",
            name="fk_document_chunks_ws_doc",
        ),
        CheckConstraint("chunk_index >= 0", name="chunk_index_non_negative"),
        CheckConstraint("token_count >= 0", name="token_count_non_negative"),
        CheckConstraint(
            "page_or_slide_number IS NULL OR page_or_slide_number >= 1",
            name="page_number_positive",
        ),
        Index("ix_document_chunks_ws_doc", "workspace_id", "document_id"),
        Index(
            "ix_document_chunks_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_with={"m": 16, "ef_construction": 64},
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
        Index(
            "ix_document_chunks_search_vector_gin",
            "search_vector",
            postgresql_using="gin",
        ),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        index=True,
        nullable=False,
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        index=True,
        nullable=False,
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    page_or_slide_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    heading_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    token_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    content_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    embedding: Mapped[list[float] | None] = mapped_column(
        Vector(EMBEDDING_DIMENSIONS),
        nullable=True,
    )
    search_vector: Mapped[str | None] = mapped_column(
        TSVECTOR,
        Computed("to_tsvector('english', content)", persisted=True),
        nullable=True,
    )

    document: Mapped[Document] = relationship(back_populates="chunks")


class Tag(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Workspace-scoped tag label for organizing documents."""

    __tablename__ = "tags"
    __table_args__ = (
        UniqueConstraint("workspace_id", "name", name="uq_tags_ws_name"),
        CheckConstraint("length(btrim(name)) > 0", name="name_not_blank"),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(64), nullable=False)

    document_tags: Mapped[list[DocumentTag]] = relationship(
        back_populates="tag",
        cascade="all, delete-orphan",
    )


class DocumentTag(Base):
    """Many-to-many join table associating documents with tags."""

    __tablename__ = "document_tags"

    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("documents.id", ondelete="CASCADE"),
        primary_key=True,
    )
    tag_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tags.id", ondelete="CASCADE"),
        primary_key=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )

    document: Mapped[Document] = relationship(back_populates="document_tags")
    tag: Mapped[Tag] = relationship(back_populates="document_tags")


class DocumentProcessingJob(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Persistent ingestion job status, error log, and retry tracker.

    NOTE: FastAPI BackgroundTasks is in-process and non-durable across crashes or
    restarts; this table records exact job history so failed/stalled runs can be
    inspected and retried explicitly.
    """

    __tablename__ = "document_processing_jobs"
    __table_args__ = (
        CheckConstraint("attempt_count >= 0", name="attempt_count_non_negative"),
        CheckConstraint("max_attempts >= 1", name="max_attempts_positive"),
        CheckConstraint("lease_generation >= 0", name="lease_generation_non_negative"),
        Index("ix_processing_jobs_ws_status_created", "workspace_id", "status", "created_at"),
        Index(
            "ix_processing_jobs_recovery",
            "status",
            "next_retry_at",
            "lease_expires_at",
        ),
        Index(
            "uq_processing_jobs_one_active_per_doc",
            "document_id",
            unique=True,
            postgresql_where=text("status IN ('pending', 'extracting', 'embedding')"),
        ),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("documents.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    status: Mapped[ProcessingStatus] = mapped_column(
        SAEnum(
            ProcessingStatus,
            name="processing_status",
            native_enum=True,
            values_callable=lambda enum_cls: [e.value for e in enum_cls],
        ),
        default=ProcessingStatus.PENDING,
        index=True,
        nullable=False,
    )
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_attempts: Mapped[int] = mapped_column(
        Integer,
        default=4,
        server_default="4",
        nullable=False,
    )
    source_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_owner: Mapped[str | None] = mapped_column(String(120), nullable=True)
    lease_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    lease_generation: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    warnings_json: Mapped[list[str]] = mapped_column(
        JSONB,
        default=list,
        server_default=text("'[]'::jsonb"),
        nullable=False,
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    document: Mapped[Document] = relationship(back_populates="processing_jobs")
