"""Repositories for users, workspaces, memberships, invitations, and audit logs."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.models.enums import WorkspaceRole, WorkspaceType
from app.models.graph_and_audit import ActivityLog
from app.models.identity import Invitation, User, WebhookEvent, Workspace, WorkspaceMember
from app.models.knowledge import Document
from app.repositories.base import BaseRepository


class UserRepository(BaseRepository[User]):
    def __init__(self, session: Session) -> None:
        super().__init__(session, User)

    def get_by_clerk_id(self, clerk_user_id: str) -> User | None:
        stmt = select(User).where(User.clerk_user_id == clerk_user_id)
        return self.session.execute(stmt).scalar_one_or_none()

    def get_by_clerk_id_for_update(self, clerk_user_id: str) -> User | None:
        stmt = select(User).where(User.clerk_user_id == clerk_user_id).with_for_update()
        return self.session.execute(stmt).scalar_one_or_none()

    def get_by_email(self, email: str) -> User | None:
        stmt = select(User).where(User.email == email.strip().lower())
        return self.session.execute(stmt).scalar_one_or_none()

    def create_user(
        self,
        *,
        clerk_user_id: str,
        email: str,
        full_name: str | None = None,
        avatar_url: str | None = None,
        clerk_updated_at: datetime | None = None,
    ) -> User:
        user = User(
            clerk_user_id=clerk_user_id,
            email=email.strip().lower(),
            full_name=full_name,
            avatar_url=avatar_url,
            clerk_updated_at=clerk_updated_at,
            is_active=True,
        )
        return self.add(user)


class WorkspaceRepository(BaseRepository[Workspace]):
    def __init__(self, session: Session) -> None:
        super().__init__(session, Workspace)

    def get_by_id_for_update(self, workspace_id: uuid.UUID) -> Workspace | None:
        stmt = select(Workspace).where(Workspace.id == workspace_id).with_for_update()
        return self.session.execute(stmt).scalar_one_or_none()

    def create_with_owner(
        self,
        *,
        owner_id: uuid.UUID,
        name: str,
        workspace_type: WorkspaceType,
        description: str | None = None,
    ) -> tuple[Workspace, WorkspaceMember]:
        workspace = Workspace(
            name=name,
            description=description,
            type=workspace_type,
            owner_id=owner_id,
        )
        self.add(workspace)

        membership = WorkspaceMember(
            workspace_id=workspace.id,
            user_id=owner_id,
            role=WorkspaceRole.OWNER,
            joined_at=datetime.now(UTC),
        )
        self.session.add(membership)
        self.session.flush()
        return workspace, membership

    def list_for_user(self, user_id: uuid.UUID) -> list[tuple[Workspace, WorkspaceRole, int, int]]:
        """Return only workspaces where ``user_id`` holds an active membership."""
        doc_count = (
            select(func.count(Document.id))
            .where(Document.workspace_id == Workspace.id)
            .correlate(Workspace)
            .scalar_subquery()
        )
        member_count = (
            select(func.count(WorkspaceMember.id))
            .where(WorkspaceMember.workspace_id == Workspace.id)
            .correlate(Workspace)
            .scalar_subquery()
        )
        stmt = (
            select(Workspace, WorkspaceMember.role, doc_count, member_count)
            .join(WorkspaceMember, WorkspaceMember.workspace_id == Workspace.id)
            .where(WorkspaceMember.user_id == user_id)
            .order_by(Workspace.created_at.desc())
        )
        rows = self.session.execute(stmt).all()
        return [(row[0], row[1], int(row[2] or 0), int(row[3] or 0)) for row in rows]

    def get_summary_counts(self, workspace_id: uuid.UUID) -> tuple[int, int]:
        docs = self.session.execute(
            select(func.count(Document.id)).where(Document.workspace_id == workspace_id)
        ).scalar_one()
        members = self.session.execute(
            select(func.count(WorkspaceMember.id)).where(
                WorkspaceMember.workspace_id == workspace_id
            )
        ).scalar_one()
        return int(docs or 0), int(members or 0)


class WorkspaceMemberRepository(BaseRepository[WorkspaceMember]):
    def __init__(self, session: Session) -> None:
        super().__init__(session, WorkspaceMember)

    def get_membership(
        self,
        *,
        workspace_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> WorkspaceMember | None:
        stmt = select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == user_id,
        )
        return self.session.execute(stmt).scalar_one_or_none()

    def list_members_with_users(
        self,
        workspace_id: uuid.UUID,
    ) -> Sequence[tuple[WorkspaceMember, User]]:
        stmt = (
            select(WorkspaceMember, User)
            .join(User, User.id == WorkspaceMember.user_id)
            .where(WorkspaceMember.workspace_id == workspace_id)
            .order_by(WorkspaceMember.joined_at.asc())
        )
        return self.session.execute(stmt).all()

    def count_owners(self, workspace_id: uuid.UUID) -> int:
        stmt = select(func.count(WorkspaceMember.id)).where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.role == WorkspaceRole.OWNER,
        )
        return int(self.session.execute(stmt).scalar_one() or 0)

    def list_owners_for_update(self, workspace_id: uuid.UUID) -> Sequence[WorkspaceMember]:
        stmt = (
            select(WorkspaceMember)
            .where(
                WorkspaceMember.workspace_id == workspace_id,
                WorkspaceMember.role == WorkspaceRole.OWNER,
            )
            .order_by(WorkspaceMember.joined_at.asc())
            .with_for_update()
        )
        return self.session.execute(stmt).scalars().all()


class InvitationRepository(BaseRepository[Invitation]):
    def __init__(self, session: Session) -> None:
        super().__init__(session, Invitation)

    def get_by_token_hash(self, token_hash: str) -> Invitation | None:
        stmt = select(Invitation).where(Invitation.token_hash == token_hash)
        return self.session.execute(stmt).scalar_one_or_none()

    def get_by_token_hash_for_update(self, token_hash: str) -> Invitation | None:
        stmt = select(Invitation).where(Invitation.token_hash == token_hash).with_for_update()
        return self.session.execute(stmt).scalar_one_or_none()

    def revoke_pending_for_email(
        self,
        *,
        workspace_id: uuid.UUID,
        email: str,
        revoked_at: datetime,
    ) -> None:
        stmt = (
            update(Invitation)
            .where(
                Invitation.workspace_id == workspace_id,
                Invitation.email == email.strip().lower(),
                Invitation.accepted_at.is_(None),
                Invitation.revoked_at.is_(None),
            )
            .values(revoked_at=revoked_at)
        )
        self.session.execute(stmt)

    def create_invitation(
        self,
        *,
        workspace_id: uuid.UUID,
        invited_by_user_id: uuid.UUID,
        email: str,
        role: WorkspaceRole,
        token_hash: str,
        expires_at: datetime,
    ) -> Invitation:
        invite = Invitation(
            workspace_id=workspace_id,
            invited_by_user_id=invited_by_user_id,
            email=email.strip().lower(),
            role=role,
            token_hash=token_hash,
            expires_at=expires_at,
        )
        return self.add(invite)


class ActivityLogRepository(BaseRepository[ActivityLog]):
    def __init__(self, session: Session) -> None:
        super().__init__(session, ActivityLog)

    def record(
        self,
        *,
        workspace_id: uuid.UUID,
        actor_user_id: uuid.UUID | None,
        action: str,
        resource_type: str,
        resource_id: uuid.UUID | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> ActivityLog:
        entry = ActivityLog(
            workspace_id=workspace_id,
            actor_user_id=actor_user_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            metadata_json=metadata or {},
        )
        return self.add(entry)


class WebhookEventRepository(BaseRepository[WebhookEvent]):
    """Atomic PostgreSQL deduplication ledger for verified webhook deliveries."""

    def __init__(self, session: Session) -> None:
        super().__init__(session, WebhookEvent)

    def claim_event(
        self,
        *,
        provider: str,
        event_id: str,
        event_type: str,
        event_occurred_at: datetime | None,
    ) -> bool:
        """Atomically insert a webhook event without committing the caller's transaction.

        Returns True if this worker claimed the event, False if ``(provider, event_id)``
        already exists. Caller MUST commit or roll back both this row and domain changes
        together so failed processing allows legitimate Svix retries.
        """
        stmt = (
            pg_insert(WebhookEvent)
            .values(
                id=uuid.uuid4(),
                provider=provider.strip().lower(),
                event_id=event_id.strip(),
                event_type=event_type.strip(),
                event_occurred_at=event_occurred_at,
                received_at=datetime.now(UTC),
            )
            .on_conflict_do_nothing(index_elements=["provider", "event_id"])
            .returning(WebhookEvent.id)
        )
        return self.session.execute(stmt).scalar_one_or_none() is not None
