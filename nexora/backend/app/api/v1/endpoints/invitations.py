"""Invitation acceptance endpoint using SHA-256 token verification."""

from __future__ import annotations

from fastapi import APIRouter

from app.api.deps import CurrentUserDep, InviteRateLimitDep, WorkspaceServiceDep
from app.schemas.identity import InvitationAcceptRequest, InvitationAcceptResponse

router = APIRouter(prefix="/invitations")


@router.post(
    "/accept",
    response_model=InvitationAcceptResponse,
    summary="Accept a shared workspace invitation",
)
def accept_invitation(
    payload: InvitationAcceptRequest,
    current_user: CurrentUserDep,
    workspace_service: WorkspaceServiceDep,
    _rate_limit: InviteRateLimitDep,
) -> InvitationAcceptResponse:
    return workspace_service.accept_invitation(
        user=current_user,
        raw_token=payload.token,
    )
