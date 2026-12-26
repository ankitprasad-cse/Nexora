"""Comprehensive RBAC, tenant isolation, invitation, and schema mass-assignment tests."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api.deps import get_current_user, get_db, get_workspace_service
from app.core.config import Settings, get_settings
from app.core.security import hash_invitation_token
from app.main import create_app
from app.models.enums import WorkspaceRole, WorkspaceType
from app.models.identity import Invitation, User, Workspace, WorkspaceMember
from app.services.workspace_service import WorkspaceService


class _FakeResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _FakeResult:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)

    def first(self) -> Any:
        return self._rows[0] if self._rows else None

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None


class _InMemoryStore:
    """Minimal in-memory repository state simulating Neon isolation rules for RBAC tests."""

    def __init__(self) -> None:
        self.users: dict[uuid.UUID, User] = {}
        self.workspaces: dict[uuid.UUID, Workspace] = {}
        self.members: dict[tuple[uuid.UUID, uuid.UUID], WorkspaceMember] = {}
        self.invitations: dict[uuid.UUID, Invitation] = {}
        self.audit_events: list[dict[str, Any]] = []

    def add_user(self, clerk_id: str, email: str, full_name: str) -> User:
        now = datetime.now(UTC)
        user = User(
            id=uuid.uuid4(),
            clerk_user_id=clerk_id,
            email=email,
            full_name=full_name,
            avatar_url=None,
            is_active=True,
            created_at=now,
            updated_at=now,
        )
        self.users[user.id] = user
        return user

    def seed_workspace(
        self,
        owner: User,
        name: str,
        ws_type: WorkspaceType = WorkspaceType.PRIVATE,
    ) -> Workspace:
        now = datetime.now(UTC)
        ws = Workspace(
            id=uuid.uuid4(),
            name=name,
            description=None,
            type=ws_type,
            owner_id=owner.id,
            created_at=now,
            updated_at=now,
        )
        self.workspaces[ws.id] = ws
        self.members[(ws.id, owner.id)] = WorkspaceMember(
            workspace_id=ws.id,
            user_id=owner.id,
            role=WorkspaceRole.OWNER,
            joined_at=now,
        )
        return ws

    def add_member(self, ws: Workspace, user: User, role: WorkspaceRole) -> None:
        self.members[(ws.id, user.id)] = WorkspaceMember(
            workspace_id=ws.id,
            user_id=user.id,
            role=role,
            joined_at=datetime.now(UTC),
        )


class _StubSession:
    """Thin session stub routing WorkspaceMemberRepository calls used by require_workspace_role."""

    def __init__(self, store: _InMemoryStore) -> None:
        self.store = store

    def execute(self, stmt: Any) -> _FakeResult:
        params = stmt.compile().params
        ws_id = next((v for k, v in params.items() if "workspace_id" in k), None)
        user_id = next((v for k, v in params.items() if "user_id" in k), None)
        if ws_id is not None and user_id is not None:
            m = self.store.members.get((ws_id, user_id))
            return _FakeResult([m] if m else [])
        return _FakeResult([])

    def close(self) -> None:
        pass


class _StubWorkspaceService(WorkspaceService):
    """WorkspaceService wired to _InMemoryStore so RBAC & token invariants execute sans Postgres."""

    def __init__(self, store: _InMemoryStore) -> None:
        self.store = store
        self.session = _StubSession(store)  # type: ignore[assignment]
        self.workspaces = _MemWorkspacesRepo(store)  # type: ignore[assignment]
        self.members = _MemMembersRepo(store)  # type: ignore[assignment]
        self.invitations = _MemInvitationsRepo(store)  # type: ignore[assignment]
        self.users = _MemUsersRepo(store)  # type: ignore[assignment]
        self.audit = _MemAuditRepo(store)  # type: ignore[assignment]


class _MemWorkspacesRepo:
    def __init__(self, store: _InMemoryStore) -> None:
        self.store = store

    def get_by_id(self, workspace_id: uuid.UUID) -> Workspace | None:
        return self.store.workspaces.get(workspace_id)

    def get_by_id_for_update(self, workspace_id: uuid.UUID) -> Workspace | None:
        return self.store.workspaces.get(workspace_id)

    def list_for_user(self, user_id: uuid.UUID) -> list[tuple[Workspace, WorkspaceRole, int, int]]:
        rows = []
        for (ws_id, uid), mem in self.store.members.items():
            if uid == user_id:
                ws = self.store.workspaces[ws_id]
                cnt = sum(1 for (wid, _) in self.store.members if wid == ws_id)
                rows.append((ws, mem.role, 0, cnt))
        return rows

    def get_summary_counts(self, workspace_id: uuid.UUID) -> tuple[int, int]:
        cnt = sum(1 for (wid, _) in self.store.members if wid == workspace_id)
        return 0, cnt

    def create_with_owner(
        self,
        *,
        owner_id: uuid.UUID,
        name: str,
        workspace_type: WorkspaceType,
        description: str | None = None,
    ) -> tuple[Workspace, WorkspaceMember]:
        now = datetime.now(UTC)
        ws = Workspace(
            id=uuid.uuid4(),
            name=name,
            description=description,
            type=workspace_type,
            owner_id=owner_id,
            created_at=now,
            updated_at=now,
        )
        mem = WorkspaceMember(
            workspace_id=ws.id,
            user_id=owner_id,
            role=WorkspaceRole.OWNER,
            joined_at=now,
        )
        self.store.workspaces[ws.id] = ws
        self.store.members[(ws.id, owner_id)] = mem
        return ws, mem

    def delete(self, workspace: Workspace) -> None:
        self.store.workspaces.pop(workspace.id, None)
        keys = [k for k in self.store.members if k[0] == workspace.id]
        for k in keys:
            self.store.members.pop(k, None)


class _MemMembersRepo:
    def __init__(self, store: _InMemoryStore) -> None:
        self.store = store

    def get_membership(
        self, *, workspace_id: uuid.UUID, user_id: uuid.UUID
    ) -> WorkspaceMember | None:
        return self.store.members.get((workspace_id, user_id))

    def list_members_with_users(
        self, workspace_id: uuid.UUID
    ) -> list[tuple[WorkspaceMember, User]]:
        return [
            (mem, self.store.users[uid])
            for (wid, uid), mem in self.store.members.items()
            if wid == workspace_id
        ]

    def count_owners(self, workspace_id: uuid.UUID) -> int:
        return len(self.list_owners_for_update(workspace_id))

    def list_owners_for_update(self, workspace_id: uuid.UUID) -> list[WorkspaceMember]:
        return [
            mem
            for (wid, _), mem in self.store.members.items()
            if wid == workspace_id and mem.role == WorkspaceRole.OWNER
        ]

    def add(self, member: WorkspaceMember) -> None:
        self.store.members[(member.workspace_id, member.user_id)] = member

    def delete(self, member: WorkspaceMember) -> None:
        self.store.members.pop((member.workspace_id, member.user_id), None)


class _MemUsersRepo:
    def __init__(self, store: _InMemoryStore) -> None:
        self.store = store

    def get_by_id(self, user_id: uuid.UUID) -> User | None:
        return self.store.users.get(user_id)

    def get_by_email(self, email: str) -> User | None:
        target = email.strip().lower()
        return next((u for u in self.store.users.values() if u.email == target), None)


class _MemInvitationsRepo:
    def __init__(self, store: _InMemoryStore) -> None:
        self.store = store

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
        inv = Invitation(
            id=uuid.uuid4(),
            workspace_id=workspace_id,
            invited_by_user_id=invited_by_user_id,
            email=email,
            role=role,
            token_hash=token_hash,
            expires_at=expires_at,
            created_at=datetime.now(UTC),
        )
        self.store.invitations[inv.id] = inv
        return inv

    def get_by_token_hash(self, token_hash: str) -> Invitation | None:
        return next(
            (i for i in self.store.invitations.values() if i.token_hash == token_hash),
            None,
        )

    def get_by_token_hash_for_update(self, token_hash: str) -> Invitation | None:
        return self.get_by_token_hash(token_hash)

    def revoke_pending_for_email(
        self,
        *,
        workspace_id: uuid.UUID,
        email: str,
        revoked_at: datetime,
    ) -> None:
        target = email.strip().lower()
        for inv in self.store.invitations.values():
            if (
                inv.workspace_id == workspace_id
                and inv.email == target
                and inv.accepted_at is None
                and inv.revoked_at is None
            ):
                inv.revoked_at = revoked_at


class _MemAuditRepo:
    def __init__(self, store: _InMemoryStore) -> None:
        self.store = store

    def record(self, **kwargs: Any) -> None:
        self.store.audit_events.append(kwargs)


class _NoOpSession:
    def __init__(self, store: _InMemoryStore) -> None:
        self._inner = _StubSession(store)

    def execute(self, stmt: Any) -> _FakeResult:
        return self._inner.execute(stmt)

    def commit(self) -> None:
        pass

    def refresh(self, _obj: Any) -> None:
        pass


def _build_client(store: _InMemoryStore, acting_user: dict[str, User]) -> TestClient:
    settings = Settings(
        _env_file=None,
        app_env="test",
        cors_origins="http://localhost:5173",
    )
    app = create_app(settings_override=settings)
    svc = _StubWorkspaceService(store)
    svc.session = _NoOpSession(store)  # type: ignore[assignment]
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_db] = lambda: svc.session
    app.dependency_overrides[get_current_user] = lambda: acting_user["user"]
    app.dependency_overrides[get_workspace_service] = lambda: svc
    return TestClient(app)


@pytest.fixture()
def env() -> tuple[_InMemoryStore, dict[str, User], User, User, User, User]:
    store = _InMemoryStore()
    owner = store.add_user("clerk_owner", "owner@example.edu", "Owner One")
    editor = store.add_user("clerk_editor", "editor@example.edu", "Editor One")
    viewer = store.add_user("clerk_viewer", "viewer@example.edu", "Viewer One")
    outsider = store.add_user("clerk_outsider", "outsider@example.edu", "Outsider")
    acting = {"user": owner}
    return store, acting, owner, editor, viewer, outsider


def test_cross_user_private_workspace_isolation(
    env: tuple[_InMemoryStore, dict[str, User], User, User, User, User],
) -> None:
    store, acting, owner, _, _, outsider = env
    private_ws = store.seed_workspace(owner, "Owner Private", WorkspaceType.PRIVATE)
    client = _build_client(store, acting)

    acting["user"] = outsider
    assert client.get(f"/api/v1/workspaces/{private_ws.id}").status_code == 403
    assert client.get(f"/api/v1/workspaces/{private_ws.id}/members").status_code == 403
    assert (
        client.patch(f"/api/v1/workspaces/{private_ws.id}", json={"name": "Hijack"}).status_code
        == 403
    )
    assert client.delete(f"/api/v1/workspaces/{private_ws.id}").status_code == 403
    assert (
        client.post(
            f"/api/v1/workspaces/{private_ws.id}/invite",
            json={"email": "x@example.edu", "role": "viewer"},
        ).status_code
        == 403
    )
    assert client.get("/api/v1/workspaces").json() == []


def test_rbac_blocks_editor_and_viewer_from_owner_actions(
    env: tuple[_InMemoryStore, dict[str, User], User, User, User, User],
) -> None:
    store, acting, owner, editor, viewer, _ = env
    shared = store.seed_workspace(owner, "Team Lab", WorkspaceType.SHARED)
    store.add_member(shared, editor, WorkspaceRole.EDITOR)
    store.add_member(shared, viewer, WorkspaceRole.VIEWER)
    client = _build_client(store, acting)

    for non_owner in (editor, viewer):
        acting["user"] = non_owner
        assert client.get(f"/api/v1/workspaces/{shared.id}").status_code == 200
        assert client.get(f"/api/v1/workspaces/{shared.id}/members").status_code == 200
        assert (
            client.patch(f"/api/v1/workspaces/{shared.id}", json={"name": "Renamed"}).status_code
            == 403
        )
        assert (
            client.post(
                f"/api/v1/workspaces/{shared.id}/invite",
                json={"email": "new@example.edu", "role": "viewer"},
            ).status_code
            == 403
        )
        assert (
            client.patch(
                f"/api/v1/workspaces/{shared.id}/members/{viewer.id}",
                json={"role": "editor"},
            ).status_code
            == 403
        )
        assert (
            client.delete(f"/api/v1/workspaces/{shared.id}/members/{viewer.id}").status_code == 403
        )
        assert client.delete(f"/api/v1/workspaces/{shared.id}").status_code == 403


def test_last_owner_protection_reassignment_and_mass_assignment(
    env: tuple[_InMemoryStore, dict[str, User], User, User, User, User],
) -> None:
    store, acting, owner, editor, _, _ = env
    shared = store.seed_workspace(owner, "Solo Shared", WorkspaceType.SHARED)
    client = _build_client(store, acting)

    # Mass assignment rejected on workspaces and user profile
    assert (
        client.post(
            "/api/v1/workspaces",
            json={"name": "Forged", "type": "private", "owner_id": str(uuid.uuid4())},
        ).status_code
        == 422
    )
    assert (
        client.patch(
            "/api/v1/users/me",
            json={"full_name": "Evil", "is_active": False, "clerk_user_id": "hijack"},
        ).status_code
        == 422
    )

    # Inviting as OWNER is rejected
    assert (
        client.post(
            f"/api/v1/workspaces/{shared.id}/invite",
            json={"email": "peer@example.edu", "role": "owner"},
        ).status_code
        == 422
    )

    # Last OWNER cannot demote or remove self
    assert (
        client.patch(
            f"/api/v1/workspaces/{shared.id}/members/{owner.id}",
            json={"role": "editor"},
        ).status_code
        == 409
    )
    assert client.delete(f"/api/v1/workspaces/{shared.id}/members/{owner.id}").status_code == 409

    # Promote a co-owner, then demote original owner -> workspace.owner_id transfers cleanly
    store.add_member(shared, editor, WorkspaceRole.EDITOR)
    assert (
        client.patch(
            f"/api/v1/workspaces/{shared.id}/members/{editor.id}",
            json={"role": "owner"},
        ).status_code
        == 200
    )
    assert (
        client.patch(
            f"/api/v1/workspaces/{shared.id}/members/{owner.id}",
            json={"role": "editor"},
        ).status_code
        == 200
    )
    assert shared.owner_id == editor.id


def test_invitation_hashing_rotation_email_match_expiry_revocation_and_reuse(
    env: tuple[_InMemoryStore, dict[str, User], User, User, User, User],
) -> None:
    store, acting, owner, _, viewer, outsider = env
    shared = store.seed_workspace(owner, "Research Hub", WorkspaceType.SHARED)
    client = _build_client(store, acting)

    # First invite is revoked when a second invite is issued to the same email
    first_token = client.post(
        f"/api/v1/workspaces/{shared.id}/invite",
        json={"email": viewer.email, "role": "viewer"},
    ).json()["invitation_token"]

    invite_resp = client.post(
        f"/api/v1/workspaces/{shared.id}/invite",
        json={"email": viewer.email, "role": "editor"},
    )
    assert invite_resp.status_code == 201
    raw_token = invite_resp.json()["invitation_token"]

    for stored_inv in store.invitations.values():
        assert stored_inv.token_hash != raw_token
        assert stored_inv.token_hash != first_token

    # Superseded first token is revoked (410 Gone)
    acting["user"] = viewer
    assert client.post("/api/v1/invitations/accept", json={"token": first_token}).status_code == 410

    # Wrong email cannot accept valid token
    acting["user"] = outsider
    assert client.post("/api/v1/invitations/accept", json={"token": raw_token}).status_code == 403

    # Correct email accepts once
    acting["user"] = viewer
    accept_ok = client.post("/api/v1/invitations/accept", json={"token": raw_token})
    assert accept_ok.status_code == 200
    assert accept_ok.json()["role"] == "editor"

    # Reusing the same token returns 409 Conflict
    assert client.post("/api/v1/invitations/accept", json={"token": raw_token}).status_code == 409

    # Expired token returns 410 Gone
    expired_raw = "expired_token_value_1234567890"
    store.invitations[uuid.uuid4()] = Invitation(
        id=uuid.uuid4(),
        workspace_id=shared.id,
        invited_by_user_id=owner.id,
        email=outsider.email,
        role=WorkspaceRole.VIEWER,
        token_hash=hash_invitation_token(expired_raw),
        expires_at=datetime.now(UTC) - timedelta(hours=1),
        created_at=datetime.now(UTC) - timedelta(hours=2),
    )
    acting["user"] = outsider
    assert client.post("/api/v1/invitations/accept", json={"token": expired_raw}).status_code == 410
