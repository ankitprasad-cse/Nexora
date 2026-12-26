"""Workspace CRUD, membership management, RBAC, and invitation endpoints."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Response, status

from app.api.deps import (
    CurrentUserDep,
    GeneralRateLimitDep,
    OwnerAccessDep,
    ViewerAccessDep,
    WorkspaceServiceDep,
)
from app.schemas.identity import (
    InvitationCreatedResponse,
    InvitationCreateRequest,
    MemberRoleUpdateRequest,
    WorkspaceCreateRequest,
    WorkspaceMemberResponse,
    WorkspaceResponse,
    WorkspaceUpdateRequest,
)

router = APIRouter(prefix="/workspaces")


@router.get("", response_model=list[WorkspaceResponse], summary="List authorized workspaces")
def list_workspaces(
    current_user: CurrentUserDep,
    _rate_limit: GeneralRateLimitDep,
    workspace_service: WorkspaceServiceDep,
) -> list[WorkspaceResponse]:
    return workspace_service.list_user_workspaces(current_user)


@router.post(
    "",
    response_model=WorkspaceResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a private or shared workspace",
)
def create_workspace(
    payload: WorkspaceCreateRequest,
    current_user: CurrentUserDep,
    _rate_limit: GeneralRateLimitDep,
    workspace_service: WorkspaceServiceDep,
) -> WorkspaceResponse:
    return workspace_service.create_workspace(
        owner=current_user,
        name=payload.name,
        workspace_type=payload.type,
        description=payload.description,
    )


@router.get(
    "/{workspace_id}",
    response_model=WorkspaceResponse,
    summary="Get an authorized workspace",
)
def get_workspace(
    access: ViewerAccessDep,
    _rate_limit: GeneralRateLimitDep,
    workspace_service: WorkspaceServiceDep,
) -> WorkspaceResponse:
    return workspace_service.get_workspace(
        workspace_id=access.workspace_id,
        membership_role=access.role,
    )


@router.patch(
    "/{workspace_id}",
    response_model=WorkspaceResponse,
    summary="Update workspace metadata (OWNER only)",
)
def update_workspace(
    payload: WorkspaceUpdateRequest,
    access: OwnerAccessDep,
    _rate_limit: GeneralRateLimitDep,
    workspace_service: WorkspaceServiceDep,
) -> WorkspaceResponse:
    return workspace_service.update_workspace(
        workspace_id=access.workspace_id,
        actor=access.user,
        name=payload.name,
        description=payload.description,
    )


@router.delete(
    "/{workspace_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a workspace (OWNER only)",
)
def delete_workspace(
    access: OwnerAccessDep,
    _rate_limit: GeneralRateLimitDep,
    workspace_service: WorkspaceServiceDep,
) -> Response:
    workspace_service.delete_workspace(workspace_id=access.workspace_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/{workspace_id}/members",
    response_model=list[WorkspaceMemberResponse],
    summary="List workspace members (members only)",
)
def list_members(
    access: ViewerAccessDep,
    _rate_limit: GeneralRateLimitDep,
    workspace_service: WorkspaceServiceDep,
) -> list[WorkspaceMemberResponse]:
    return workspace_service.list_members(access.workspace_id)


@router.patch(
    "/{workspace_id}/members/{user_id}",
    response_model=WorkspaceMemberResponse,
    summary="Update a member's role (OWNER only)",
)
def update_member_role(
    user_id: uuid.UUID,
    payload: MemberRoleUpdateRequest,
    access: OwnerAccessDep,
    _rate_limit: GeneralRateLimitDep,
    workspace_service: WorkspaceServiceDep,
) -> WorkspaceMemberResponse:
    return workspace_service.update_member_role(
        workspace_id=access.workspace_id,
        actor=access.user,
        target_user_id=user_id,
        new_role=payload.role,
    )


@router.delete(
    "/{workspace_id}/members/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove a member from a workspace (OWNER only)",
)
def remove_member(
    user_id: uuid.UUID,
    access: OwnerAccessDep,
    _rate_limit: GeneralRateLimitDep,
    workspace_service: WorkspaceServiceDep,
) -> Response:
    workspace_service.remove_member(
        workspace_id=access.workspace_id,
        actor=access.user,
        target_user_id=user_id,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{workspace_id}/invite",
    response_model=InvitationCreatedResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Invite a collaborator to a shared workspace (OWNER only)",
)
def invite_member(
    payload: InvitationCreateRequest,
    access: OwnerAccessDep,
    _rate_limit: GeneralRateLimitDep,
    workspace_service: WorkspaceServiceDep,
) -> InvitationCreatedResponse:
    return workspace_service.create_invitation(
        workspace_id=access.workspace_id,
        actor=access.user,
        email=payload.email,
        role=payload.role,
        expires_in_hours=payload.expires_in_hours,
    )
