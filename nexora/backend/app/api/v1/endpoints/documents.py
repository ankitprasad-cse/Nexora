"""Workspace-scoped document upload, verification, download, update, and cleanup endpoints."""

from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Query, Response, status

from app.api.deps import (
    ComputeRateLimitDep,
    DocumentServiceDep,
    EditorAccessDep,
    GeneralRateLimitDep,
    OwnerAccessDep,
    SettingsDep,
    ViewerAccessDep,
)
from app.models.enums import DocumentFormat, DocumentUploadStatus, ProcessingStatus
from app.schemas.documents import (
    DocumentDownloadUrlResponse,
    DocumentResponse,
    DocumentStatusResponse,
    DocumentUpdateRequest,
    DocumentUploadUrlRequest,
    DocumentUploadUrlResponse,
    StaleCleanupResponse,
)
from app.services.ingestion_service import dispatch_ingestion_job

router = APIRouter(prefix="/workspaces/{workspace_id}/documents")


@router.post(
    "/upload-url",
    response_model=DocumentUploadUrlResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Request a presigned R2 PUT URL for a validated document upload (EDITOR+)",
)
def create_upload_url(
    payload: DocumentUploadUrlRequest,
    access: EditorAccessDep,
    _rate_limit: ComputeRateLimitDep,
    document_service: DocumentServiceDep,
) -> DocumentUploadUrlResponse:
    return document_service.create_upload_url(
        workspace_id=access.workspace_id,
        actor=access.user,
        filename=payload.filename,
        content_type=payload.content_type,
        size_bytes=payload.size_bytes,
        title=payload.title,
        collection_id=payload.collection_id,
    )


@router.post(
    "/cleanup-stale",
    response_model=StaleCleanupResponse,
    summary="Purge expired awaiting_upload records and R2 objects (OWNER only)",
)
def cleanup_stale_uploads(
    access: OwnerAccessDep,
    _rate_limit: ComputeRateLimitDep,
    document_service: DocumentServiceDep,
) -> StaleCleanupResponse:
    return document_service.cleanup_stale_uploads(
        workspace_id=access.workspace_id,
        actor=access.user,
        actor_role=access.role,
    )


@router.get(
    "",
    response_model=list[DocumentResponse],
    summary="List documents in an authorized workspace (VIEWER+)",
)
def list_documents(
    access: ViewerAccessDep,
    _rate_limit: GeneralRateLimitDep,
    document_service: DocumentServiceDep,
    collection_id: uuid.UUID | None = Query(default=None),
    doc_format: DocumentFormat | None = Query(default=None, alias="format"),
    upload_status: DocumentUploadStatus | None = Query(default=None),
    processing_status: ProcessingStatus | None = Query(default=None),
    q: str | None = Query(default=None, max_length=120),
    sort: Literal["recent", "title", "size"] = Query(default="recent"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> list[DocumentResponse]:
    return document_service.list_documents(
        workspace_id=access.workspace_id,
        collection_id=collection_id,
        doc_format=doc_format,
        upload_status=upload_status,
        processing_status=processing_status,
        q=q,
        sort=sort,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/{document_id}",
    response_model=DocumentResponse,
    summary="Get document metadata in an authorized workspace (VIEWER+)",
)
def get_document(
    document_id: uuid.UUID,
    access: ViewerAccessDep,
    _rate_limit: GeneralRateLimitDep,
    document_service: DocumentServiceDep,
) -> DocumentResponse:
    return document_service.get_document(
        workspace_id=access.workspace_id,
        document_id=document_id,
    )


@router.post(
    "/{document_id}/confirm",
    response_model=DocumentResponse,
    summary="Verify R2 upload (HEAD + stream + SHA-256) and enqueue ingestion (EDITOR+)",
)
def confirm_upload(
    document_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    access: EditorAccessDep,
    _rate_limit: ComputeRateLimitDep,
    document_service: DocumentServiceDep,
    settings: SettingsDep,
) -> DocumentResponse:
    def _schedule(job_id: uuid.UUID) -> None:
        background_tasks.add_task(
            dispatch_ingestion_job,
            job_id=job_id,
            workspace_id=access.workspace_id,
            document_id=document_id,
            settings=settings,
        )

    return document_service.confirm_upload(
        workspace_id=access.workspace_id,
        document_id=document_id,
        actor=access.user,
        on_job_enqueued=_schedule,
    )


@router.get(
    "/{document_id}/status",
    response_model=DocumentStatusResponse,
    summary="Inspect document upload verification and ingestion job status (VIEWER+)",
)
def get_document_status(
    document_id: uuid.UUID,
    access: ViewerAccessDep,
    _rate_limit: GeneralRateLimitDep,
    document_service: DocumentServiceDep,
) -> DocumentStatusResponse:
    return document_service.get_document_status(
        workspace_id=access.workspace_id,
        document_id=document_id,
    )


@router.post(
    "/{document_id}/retry",
    response_model=DocumentStatusResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Create a fresh ingestion job with a new retry budget (EDITOR+)",
)
def retry_ingestion(
    document_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    access: EditorAccessDep,
    _rate_limit: ComputeRateLimitDep,
    document_service: DocumentServiceDep,
    settings: SettingsDep,
) -> DocumentStatusResponse:
    def _schedule(job_id: uuid.UUID) -> None:
        background_tasks.add_task(
            dispatch_ingestion_job,
            job_id=job_id,
            workspace_id=access.workspace_id,
            document_id=document_id,
            settings=settings,
        )

    return document_service.retry_ingestion(
        workspace_id=access.workspace_id,
        document_id=document_id,
        actor=access.user,
        on_job_enqueued=_schedule,
    )


@router.get(
    "/{document_id}/download-url",
    response_model=DocumentDownloadUrlResponse,
    summary="Generate a short-lived attachment download URL (VIEWER+)",
)
def get_download_url(
    document_id: uuid.UUID,
    access: ViewerAccessDep,
    _rate_limit: ComputeRateLimitDep,
    document_service: DocumentServiceDep,
) -> DocumentDownloadUrlResponse:
    return document_service.get_download_url(
        workspace_id=access.workspace_id,
        document_id=document_id,
    )


@router.patch(
    "/{document_id}",
    response_model=DocumentResponse,
    summary="Rename a document or move it between workspace collections (EDITOR+)",
)
def update_document(
    document_id: uuid.UUID,
    payload: DocumentUpdateRequest,
    access: EditorAccessDep,
    _rate_limit: GeneralRateLimitDep,
    document_service: DocumentServiceDep,
) -> DocumentResponse:
    return document_service.update_document(
        workspace_id=access.workspace_id,
        document_id=document_id,
        actor=access.user,
        title=payload.title,
        collection_id=payload.collection_id,
        update_collection="collection_id" in payload.model_fields_set,
    )


@router.post(
    "/{document_id}/retry-upload",
    response_model=DocumentUploadUrlResponse,
    summary="Rotate key and issue a fresh presigned PUT URL for a failed/pending upload (EDITOR+)",
)
def retry_upload(
    document_id: uuid.UUID,
    access: EditorAccessDep,
    _rate_limit: ComputeRateLimitDep,
    document_service: DocumentServiceDep,
) -> DocumentUploadUrlResponse:
    return document_service.retry_upload(
        workspace_id=access.workspace_id,
        document_id=document_id,
        actor=access.user,
    )


@router.delete(
    "/{document_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a document and its R2 object (OWNER or uploading EDITOR)",
)
def delete_document(
    document_id: uuid.UUID,
    access: EditorAccessDep,
    _rate_limit: GeneralRateLimitDep,
    document_service: DocumentServiceDep,
) -> Response:
    document_service.delete_document(
        workspace_id=access.workspace_id,
        document_id=document_id,
        actor=access.user,
        actor_role=access.role,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
