"""Read-only workspace-scoped tag listing endpoint supporting Smart Search filters."""

from __future__ import annotations

from fastapi import APIRouter, Query

from app.api.deps import DbSessionDep, GeneralRateLimitDep, ViewerAccessDep
from app.repositories.tenant import TagRepository
from app.schemas.retrieval import TagResponse

router = APIRouter(prefix="/workspaces/{workspace_id}/tags")


@router.get(
    "",
    response_model=list[TagResponse],
    summary="List tags belonging to the authorized workspace (VIEWER+)",
)
def list_workspace_tags(
    access: ViewerAccessDep,
    _rate_limit: GeneralRateLimitDep,
    db: DbSessionDep,
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> list[TagResponse]:
    tags = TagRepository(db).list_in_workspace(
        workspace_id=access.workspace_id,
        limit=limit,
        offset=offset,
    )
    return [
        TagResponse(
            id=tag.id,
            workspace_id=tag.workspace_id,
            name=tag.name,
        )
        for tag in tags
    ]
