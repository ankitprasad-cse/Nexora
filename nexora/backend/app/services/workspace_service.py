"""Workspace lifecycle, RBAC enforcement, membership management, and invitation service."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.exceptions import (
    ConflictError,
    ForbiddenWorkspaceError,
    GoneError,
    ResourceNotFoundError,
)
from app.core.security import (
    generate_invitation_token,
    hash_invitation_token,
    verify_invitation_token_digest,
)
from app.models.enums import WorkspaceRole, WorkspaceType
from app.models.identity import User, Workspace, WorkspaceMember
from app.repositories.identity import (
    ActivityLogRepository,
    InvitationRepository,
    UserRepository,
    WorkspaceMemberRepository,
    WorkspaceRepository,
)
from app.schemas.identity import (
    InvitationAcceptResponse,
    InvitationCreatedResponse,
    WorkspaceMemberResponse,
    WorkspaceResponse,
)
from app.services.base import BaseService


class WorkspaceService(BaseService):
    """Business logic enforcing OWNER, EDITOR, and VIEWER authorization server-side."""

    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        super().__init__(settings)
        self.session = session
        self.workspaces = WorkspaceRepository(session)
        self.members = WorkspaceMemberRepository(session)
        self.invitations = InvitationRepository(session)
        self.users = UserRepository(session)
        self.audit = ActivityLogRepository(session)

    def _to_response(
        self,
        workspace: Workspace,
        role: WorkspaceRole,
        doc_count: int,
        member_count: int,
    ) -> WorkspaceResponse:
        return WorkspaceResponse(
            id=workspace.id,
            name=workspace.name,
            description=workspace.description,
            type=workspace.type,
            owner_id=workspace.owner_id,
            role=role,
            document_count=doc_count,
            member_count=member_count,
            created_at=workspace.created_at,
            updated_at=workspace.updated_at,
        )

    def list_user_workspaces(self, user: User) -> list[WorkspaceResponse]:
        rows = self.workspaces.list_for_user(user.id)
        return [self._to_response(ws, role, docs, cnt) for ws, role, docs, cnt in rows]

    def get_workspace(
        self,
        *,
        workspace_id: uuid.UUID,
        membership_role: WorkspaceRole,
    ) -> WorkspaceResponse:
        workspace = self.workspaces.get_by_id(workspace_id)
        if workspace is None:
            raise ResourceNotFoundError("Workspace not found.")
        docs, members = self.workspaces.get_summary_counts(workspace_id)
        return self._to_response(workspace, membership_role, docs, members)

    def create_workspace(
        self,
        *,
        owner: User,
        name: str,
        workspace_type: WorkspaceType,
        description: str | None = None,
    ) -> WorkspaceResponse:
        workspace, membership = self.workspaces.create_with_owner(
            owner_id=owner.id,
            name=name,
            workspace_type=workspace_type,
            description=description,
        )
        self.audit.record(
            workspace_id=workspace.id,
            actor_user_id=owner.id,
            action="workspace.created",
            resource_type="workspace",
            resource_id=workspace.id,
            metadata={"type": workspace_type.value, "name": name},
        )
        self.session.commit()
        self.session.refresh(workspace)
        return self._to_response(workspace, membership.role, 0, 1)

    def update_workspace(
        self,
        *,
        workspace_id: uuid.UUID,
        actor: User,
        name: str | None,
        description: str | None,
    ) -> WorkspaceResponse:
        workspace = self.workspaces.get_by_id(workspace_id)
        if workspace is None:
            raise ResourceNotFoundError("Workspace not found.")
        if name is not None:
            workspace.name = name
        if description is not None:
            workspace.description = description
        self.audit.record(
            workspace_id=workspace_id,
            actor_user_id=actor.id,
            action="workspace.updated",
            resource_type="workspace",
            resource_id=workspace_id,
        )
        self.session.commit()
        self.session.refresh(workspace)
        docs, members = self.workspaces.get_summary_counts(workspace_id)
        return self._to_response(workspace, WorkspaceRole.OWNER, docs, members)

    def delete_workspace(self, *, workspace_id: uuid.UUID) -> None:
        workspace = self.workspaces.get_by_id(workspace_id)
        if workspace is None:
            raise ResourceNotFoundError("Workspace not found.")
        self.workspaces.delete(workspace)
        self.session.commit()

    def list_members(self, workspace_id: uuid.UUID) -> list[WorkspaceMemberResponse]:
        rows = self.members.list_members_with_users(workspace_id)
        return [
            WorkspaceMemberResponse(
                user_id=user.id,
                email=user.email,
                full_name=user.full_name,
                avatar_url=user.avatar_url,
                role=member.role,
                joined_at=member.joined_at,
            )
            for member, user in rows
        ]

    def update_member_role(
        self,
        *,
        workspace_id: uuid.UUID,
        actor: User,
        target_user_id: uuid.UUID,
        new_role: WorkspaceRole,
    ) -> WorkspaceMemberResponse:
        workspace = self.workspaces.get_by_id_for_update(workspace_id)
        if workspace is None:
            raise ResourceNotFoundError("Workspace not found.")

        membership = self.members.get_membership(
            workspace_id=workspace_id,
            user_id=target_user_id,
        )
        if membership is None:
            raise ResourceNotFoundError("Member not found in this workspace.")

        if membership.role == WorkspaceRole.OWNER and new_role != WorkspaceRole.OWNER:
            owners = list(self.members.list_owners_for_update(workspace_id))
            if len(owners) <= 1:
                raise ConflictError(
                    "Cannot demote the last OWNER of a workspace.",
                    code="LAST_OWNER_PROTECTED",
                )
            if workspace.owner_id == target_user_id:
                successor = next(o for o in owners if o.user_id != target_user_id)
                workspace.owner_id = successor.user_id

        membership.role = new_role
        self.audit.record(
            workspace_id=workspace_id,
            actor_user_id=actor.id,
            action="member.role_updated",
            resource_type="workspace_member",
            resource_id=target_user_id,
            metadata={"role": new_role.value},
        )
        self.session.commit()
        user = self.users.get_by_id(target_user_id)
        if user is None:
            raise ResourceNotFoundError("User record not found.")
        return WorkspaceMemberResponse(
            user_id=user.id,
            email=user.email,
            full_name=user.full_name,
            avatar_url=user.avatar_url,
            role=membership.role,
            joined_at=membership.joined_at,
        )

    def remove_member(
        self,
        *,
        workspace_id: uuid.UUID,
        actor: User,
        target_user_id: uuid.UUID,
    ) -> None:
        workspace = self.workspaces.get_by_id_for_update(workspace_id)
        if workspace is None:
            raise ResourceNotFoundError("Workspace not found.")

        membership = self.members.get_membership(
            workspace_id=workspace_id,
            user_id=target_user_id,
        )
        if membership is None:
            raise ResourceNotFoundError("Member not found in this workspace.")

        if membership.role == WorkspaceRole.OWNER:
            owners = list(self.members.list_owners_for_update(workspace_id))
            if len(owners) <= 1:
                raise ConflictError(
                    "Cannot remove the last OWNER of a workspace.",
                    code="LAST_OWNER_PROTECTED",
                )
            if workspace.owner_id == target_user_id:
                successor = next(o for o in owners if o.user_id != target_user_id)
                workspace.owner_id = successor.user_id

        self.members.delete(membership)
        self.audit.record(
            workspace_id=workspace_id,
            actor_user_id=actor.id,
            action="member.removed",
            resource_type="workspace_member",
            resource_id=target_user_id,
        )
        self.session.commit()

    def create_invitation(
        self,
        *,
        workspace_id: uuid.UUID,
        actor: User,
        email: str,
        role: WorkspaceRole,
        expires_in_hours: int = 72,
    ) -> InvitationCreatedResponse:
        workspace = self.workspaces.get_by_id(workspace_id)
        if workspace is None:
            raise ResourceNotFoundError("Workspace not found.")
        if workspace.type == WorkspaceType.PRIVATE:
            raise ConflictError(
                "Cannot invite collaborators to a private workspace.",
                code="PRIVATE_WORKSPACE_NO_INVITES",
            )
        if role == WorkspaceRole.OWNER:
            raise ForbiddenWorkspaceError("Invitations cannot grant the OWNER role.")

        normalized_email = email.strip().lower()
        existing_user = self.users.get_by_email(normalized_email)
        if existing_user is not None:
            existing_member = self.members.get_membership(
                workspace_id=workspace_id,
                user_id=existing_user.id,
            )
            if existing_member is not None:
                raise ConflictError(
                    "User is already a member of this workspace.",
                    code="ALREADY_MEMBER",
                )

        now = datetime.now(UTC)
        self.invitations.revoke_pending_for_email(
            workspace_id=workspace_id,
            email=normalized_email,
            revoked_at=now,
        )

        raw_token = generate_invitation_token()
        token_hash = hash_invitation_token(raw_token)
        expires_at = now + timedelta(hours=expires_in_hours)

        invitation = self.invitations.create_invitation(
            workspace_id=workspace_id,
            invited_by_user_id=actor.id,
            email=normalized_email,
            role=role,
            token_hash=token_hash,
            expires_at=expires_at,
        )
        self.audit.record(
            workspace_id=workspace_id,
            actor_user_id=actor.id,
            action="member.invited",
            resource_type="invitation",
            resource_id=invitation.id,
            metadata={"email": normalized_email, "role": role.value},
        )
        self.session.commit()
        return InvitationCreatedResponse(
            id=invitation.id,
            workspace_id=workspace_id,
            email=normalized_email,
            role=role,
            expires_at=expires_at,
            invitation_token=raw_token,
            message="Invitation created. Share this token securely; it will not be shown again.",
        )

    def accept_invitation(
        self,
        *,
        user: User,
        raw_token: str,
    ) -> InvitationAcceptResponse:
        cleaned_token = raw_token.strip()
        token_hash = hash_invitation_token(cleaned_token)
        invitation = self.invitations.get_by_token_hash_for_update(token_hash)
        if invitation is None or not verify_invitation_token_digest(
            cleaned_token,
            invitation.token_hash,
        ):
            raise ResourceNotFoundError("Invitation token is invalid.")

        if invitation.revoked_at is not None:
            raise GoneError("Invitation has been revoked.", code="INVITATION_REVOKED")
        if invitation.accepted_at is not None:
            raise ConflictError("Invitation has already been accepted.", code="INVITATION_USED")

        now = datetime.now(UTC)
        expires = invitation.expires_at
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        if expires <= now:
            raise GoneError("Invitation has expired.", code="INVITATION_EXPIRED")

        if user.email.strip().lower() != invitation.email.strip().lower():
            raise ForbiddenWorkspaceError(
                "This invitation was issued to a different email address."
            )

        existing = self.members.get_membership(
            workspace_id=invitation.workspace_id,
            user_id=user.id,
        )
        effective_role = existing.role if existing is not None else invitation.role
        if existing is None:
            self.members.add(
                WorkspaceMember(
                    workspace_id=invitation.workspace_id,
                    user_id=user.id,
                    role=invitation.role,
                    joined_at=now,
                )
            )
        invitation.accepted_at = now
        self.audit.record(
            workspace_id=invitation.workspace_id,
            actor_user_id=user.id,
            action="member.joined",
            resource_type="workspace_member",
            resource_id=user.id,
            metadata={"role": effective_role.value},
        )
        self.session.commit()
        return InvitationAcceptResponse(
            workspace_id=invitation.workspace_id,
            role=effective_role,
            message="Invitation accepted. You now have access to the workspace.",
        )
