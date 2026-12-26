"""Workspace-scoped semantic, keyword, and hybrid RRF retrieval endpoints."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Query

from app.api.deps import (
    ComputeRateLimitDep,
    GeneralRateLimitDep,
    RetrievalServiceDep,
    ViewerAccessDep,
)
from app.core.exceptions import NexoraError
from app.models.enums import DocumentFormat
from app.schemas.retrieval import (
    HybridSearchRequest,
    RetrievalSearchResponse,
    SemanticSearchRequest,
)

router = APIRouter(prefix="/workspaces/{workspace_id}/search")


def _validate_query_uuid_list(
    values: list[uuid.UUID] | None,
    *,
    field_name: str,
    max_items: int,
) -> list[uuid.UUID] | None:
    if not values:
        return None
    seen: set[uuid.UUID] = set()
    unique: list[uuid.UUID] = []
    for item in values:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    if len(unique) > max_items:
        raise NexoraError(
            f"Too many {field_name} values supplied (maximum {max_items}).",
            code="VALIDATION_ERROR",
            status_code=422,
        )
    return unique


@router.post(
    "/semantic",
    response_model=RetrievalSearchResponse,
    summary="Run workspace-isolated pgvector semantic similarity search (VIEWER+)",
)
def semantic_search(
    payload: SemanticSearchRequest,
    access: ViewerAccessDep,
    _rate_limit: ComputeRateLimitDep,
    retrieval_service: RetrievalServiceDep,
) -> RetrievalSearchResponse:
    return retrieval_service.search_semantic(
        workspace_id=access.workspace_id,
        query=payload.query,
        collection_id=payload.collection_id,
        document_ids=payload.document_ids,
        doc_format=payload.format,
        tag_ids=payload.tag_ids,
        min_similarity=payload.min_similarity,
        limit=payload.limit,
        offset=payload.offset,
    )


@router.post(
    "/hybrid",
    response_model=RetrievalSearchResponse,
    summary="Run workspace-isolated RRF hybrid (semantic + full-text) search (VIEWER+)",
)
def hybrid_search(
    payload: HybridSearchRequest,
    access: ViewerAccessDep,
    _rate_limit: ComputeRateLimitDep,
    retrieval_service: RetrievalServiceDep,
) -> RetrievalSearchResponse:
    return retrieval_service.search_hybrid(
        workspace_id=access.workspace_id,
        query=payload.query,
        collection_id=payload.collection_id,
        document_ids=payload.document_ids,
        doc_format=payload.format,
        tag_ids=payload.tag_ids,
        min_similarity=payload.min_similarity,
        limit=payload.limit,
        offset=payload.offset,
    )


@router.get(
    "/keyword",
    response_model=RetrievalSearchResponse,
    summary="Run workspace-isolated PostgreSQL full-text keyword search (VIEWER+)",
)
def keyword_search(
    access: ViewerAccessDep,
    _rate_limit: GeneralRateLimitDep,
    retrieval_service: RetrievalServiceDep,
    q: str = Query(..., min_length=1, max_length=500),
    collection_id: uuid.UUID | None = Query(default=None),
    document_id: list[uuid.UUID] | None = Query(default=None),
    doc_format: DocumentFormat | None = Query(default=None, alias="format"),
    tag_id: list[uuid.UUID] | None = Query(default=None),
    limit: int | None = Query(default=None, ge=1, le=50),
    offset: int = Query(default=0, ge=0, le=200),
) -> RetrievalSearchResponse:
    doc_ids = _validate_query_uuid_list(
        document_id,
        field_name="document_id",
        max_items=50,
    )
    tag_ids = _validate_query_uuid_list(
        tag_id,
        field_name="tag_id",
        max_items=20,
    )
    return retrieval_service.search_keyword(
        workspace_id=access.workspace_id,
        query=q,
        collection_id=collection_id,
        document_ids=doc_ids,
        doc_format=doc_format,
        tag_ids=tag_ids,
        limit=limit,
        offset=offset,
    )
