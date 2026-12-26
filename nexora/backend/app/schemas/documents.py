"""Strict Pydantic v2 schemas for document uploads, metadata, downloads, and cleanup."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.enums import DocumentFormat, DocumentUploadStatus, ProcessingStatus


class DocumentUploadUrlRequest(BaseModel):
    """Client declaration for requesting a presigned R2 PUT URL.

    Server-owned fields (workspace_id, uploaded_by, r2_object_key, upload_status,
    storage_verified, sha256_checksum) are forbidden via ``extra="forbid"``.
    """

    model_config = ConfigDict(extra="forbid")

    filename: str = Field(..., min_length=1, max_length=255)
    content_type: str = Field(..., min_length=3, max_length=160)
    size_bytes: int = Field(..., ge=1)
    title: str | None = Field(default=None, max_length=300)
    collection_id: uuid.UUID | None = None

    @field_validator("filename", "content_type")
    @classmethod
    def strip_required(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field cannot be blank.")
        return cleaned

    @field_validator("title")
    @classmethod
    def strip_optional_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class ProcessingJobSummary(BaseModel):
    """Sanitized processing job state (never exposes internal lease_token secrets)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    document_id: uuid.UUID
    status: ProcessingStatus
    attempt_count: int
    max_attempts: int
    lease_generation: int
    lease_expires_at: datetime | None = None
    is_lease_expired: bool = False
    next_retry_at: datetime | None = None
    warnings: list[str] = Field(default_factory=list)
    last_error: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    created_at: datetime


class DocumentResponse(BaseModel):
    """Safe document metadata returned to authorized workspace members."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    workspace_id: uuid.UUID
    collection_id: uuid.UUID | None = None
    uploaded_by: uuid.UUID | None = None
    title: str
    original_filename: str
    format: DocumentFormat
    mime_type: str
    size_bytes: int
    upload_status: DocumentUploadStatus
    storage_verified: bool
    sha256_checksum: str | None = None
    indexed_sha256: str | None = None
    uploaded_at: datetime | None = None
    processing_status: ProcessingStatus
    chunk_count: int
    last_error: str | None = None
    latest_job: ProcessingJobSummary | None = None
    created_at: datetime
    updated_at: datetime


class DocumentStatusResponse(BaseModel):
    """Lightweight polling response for document ingestion progress and errors."""

    document_id: uuid.UUID
    workspace_id: uuid.UUID
    upload_status: DocumentUploadStatus
    storage_verified: bool
    processing_status: ProcessingStatus
    chunk_count: int
    sha256_checksum: str | None = None
    indexed_sha256: str | None = None
    last_error: str | None = None
    latest_job: ProcessingJobSummary | None = None


class DocumentUploadUrlResponse(BaseModel):
    """Response containing the document record and single-use presigned PUT details."""

    document: DocumentResponse
    upload_url: str
    method: Literal["PUT"] = "PUT"
    required_headers: dict[str, str]
    expires_in_seconds: int


class DocumentDownloadUrlResponse(BaseModel):
    """Short-lived attachment download URL for a verified workspace document."""

    document_id: uuid.UUID
    download_url: str
    filename: str
    expires_in_seconds: int


class DocumentUpdateRequest(BaseModel):
    """Rename a document or move it to another collection in the same workspace."""

    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=300)
    collection_id: uuid.UUID | None = None

    @field_validator("title")
    @classmethod
    def validate_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Document title cannot be blank.")
        return cleaned


class StaleCleanupResponse(BaseModel):
    """Summary returned when a workspace OWNER purges stale awaiting_upload rows."""

    deleted_count: int
    r2_objects_deleted: int
    deleted_document_ids: list[uuid.UUID]
