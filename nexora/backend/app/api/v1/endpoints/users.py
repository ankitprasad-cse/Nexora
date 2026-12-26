"""Authenticated user profile endpoints."""

from __future__ import annotations

from fastapi import APIRouter

from app.api.deps import AuthSyncServiceDep, CurrentUserDep, GeneralRateLimitDep
from app.schemas.identity import UserResponse, UserUpdateRequest

router = APIRouter(prefix="/users")


@router.get(
    "/me",
    response_model=UserResponse,
    summary="Get authenticated user profile",
)
def get_me(
    current_user: CurrentUserDep,
    _rate_limit: GeneralRateLimitDep,
) -> UserResponse:
    return UserResponse.model_validate(current_user)


@router.patch(
    "/me",
    response_model=UserResponse,
    summary="Update authenticated user profile",
)
def update_me(
    payload: UserUpdateRequest,
    current_user: CurrentUserDep,
    _rate_limit: GeneralRateLimitDep,
    auth_service: AuthSyncServiceDep,
) -> UserResponse:
    updated = auth_service.update_user_profile(current_user, full_name=payload.full_name)
    return UserResponse.model_validate(updated)
