"""Pydantic schemas for users, workspaces, memberships, and invitations."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.enums import WorkspaceRole, WorkspaceType


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    clerk_user_id: str
    email: str
    full_name: str | None = None
    avatar_url: str | None = None
    created_at: datetime
    updated_at: datetime


class UserUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    full_name: str = Field(..., min_length=1, max_length=200)

    @field_validator("full_name")
    @classmethod
    def strip_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Full name cannot be blank.")
        return cleaned


class WorkspaceCreateRequest(BaseModel):
    """Owner is ALWAYS derived from the verified Clerk JWT, never the request body."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=2, max_length=160)
    description: str | None = Field(default=None, max_length=1000)
    type: WorkspaceType = WorkspaceType.PRIVATE

    @field_validator("name")
    @classmethod
    def strip_ws_name(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("Workspace name must be at least 2 characters.")
        return cleaned


class WorkspaceUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=2, max_length=160)
    description: str | None = Field(default=None, max_length=1000)

    @field_validator("name")
    @classmethod
    def strip_optional_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("Workspace name must be at least 2 characters.")
        return cleaned


class WorkspaceResponse(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None = None
    type: WorkspaceType
    owner_id: uuid.UUID
    role: WorkspaceRole
    document_count: int = 0
    member_count: int = 1
    created_at: datetime
    updated_at: datetime


class WorkspaceMemberResponse(BaseModel):
    user_id: uuid.UUID
    email: str
    full_name: str | None = None
    avatar_url: str | None = None
    role: WorkspaceRole
    joined_at: datetime


class MemberRoleUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: WorkspaceRole


class InvitationCreateRequest(BaseModel):
    """Owners may invite EDITOR or VIEWER members only (never OWNER)."""

    model_config = ConfigDict(extra="forbid")

    email: str = Field(..., min_length=3, max_length=320)
    role: Literal[WorkspaceRole.EDITOR, WorkspaceRole.VIEWER] = WorkspaceRole.VIEWER
    expires_in_hours: int = Field(default=72, ge=1, le=336)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if "@" not in cleaned or "." not in cleaned.split("@", 1)[-1]:
            raise ValueError("Provide a valid email address.")
        return cleaned


class InvitationCreatedResponse(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    email: str
    role: WorkspaceRole
    expires_at: datetime
    # Returned exactly once upon creation; PostgreSQL stores only token_hash (SHA-256).
    invitation_token: str
    message: str


class InvitationAcceptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(..., min_length=16, max_length=256)


class InvitationAcceptResponse(BaseModel):
    workspace_id: uuid.UUID
    role: WorkspaceRole
    message: str
