"""Workspace-scoped Collections CRUD endpoints."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Query, Response, status

from app.api.deps import (
    CollectionServiceDep,
    EditorAccessDep,
    GeneralRateLimitDep,
    OwnerAccessDep,
    ViewerAccessDep,
)
from app.schemas.collections import (
    CollectionCreateRequest,
    CollectionResponse,
    CollectionUpdateRequest,
)

router = APIRouter(prefix="/workspaces/{workspace_id}/collections")


@router.get(
    "",
    response_model=list[CollectionResponse],
    summary="List collections in an authorized workspace (VIEWER+)",
)
def list_collections(
    access: ViewerAccessDep,
    _rate_limit: GeneralRateLimitDep,
    collection_service: CollectionServiceDep,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> list[CollectionResponse]:
    return collection_service.list_collections(
        workspace_id=access.workspace_id,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/{collection_id}",
    response_model=CollectionResponse,
    summary="Get collection details and document count (VIEWER+)",
)
def get_collection(
    collection_id: uuid.UUID,
    access: ViewerAccessDep,
    _rate_limit: GeneralRateLimitDep,
    collection_service: CollectionServiceDep,
) -> CollectionResponse:
    return collection_service.get_collection(
        workspace_id=access.workspace_id,
        collection_id=collection_id,
    )


@router.post(
    "",
    response_model=CollectionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new collection inside an authorized workspace (EDITOR+)",
)
def create_collection(
    payload: CollectionCreateRequest,
    access: EditorAccessDep,
    _rate_limit: GeneralRateLimitDep,
    collection_service: CollectionServiceDep,
) -> CollectionResponse:
    return collection_service.create_collection(
        workspace_id=access.workspace_id,
        actor=access.user,
        name=payload.name,
        description=payload.description,
    )


@router.patch(
    "/{collection_id}",
    response_model=CollectionResponse,
    summary="Update a collection name or description (EDITOR+)",
)
def update_collection(
    collection_id: uuid.UUID,
    payload: CollectionUpdateRequest,
    access: EditorAccessDep,
    _rate_limit: GeneralRateLimitDep,
    collection_service: CollectionServiceDep,
) -> CollectionResponse:
    return collection_service.update_collection(
        workspace_id=access.workspace_id,
        collection_id=collection_id,
        actor=access.user,
        name=payload.name,
        update_name="name" in payload.model_fields_set,
        description=payload.description,
        update_description="description" in payload.model_fields_set,
    )


@router.delete(
    "/{collection_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a collection while keeping member documents unassigned (OWNER only)",
)
def delete_collection(
    collection_id: uuid.UUID,
    access: OwnerAccessDep,
    _rate_limit: GeneralRateLimitDep,
    collection_service: CollectionServiceDep,
) -> Response:
    collection_service.delete_collection(
        workspace_id=access.workspace_id,
        collection_id=collection_id,
        actor=access.user,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
