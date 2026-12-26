"""RBAC, tenant-isolation, ordering, and pagination tests for GET /workspaces/{id}/tags."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi.testclient import TestClient

from app.api.deps import get_current_user, get_db
from app.core.config import Settings, get_settings
from app.main import create_app
from app.models.enums import WorkspaceRole, WorkspaceType
from app.models.identity import User, Workspace, WorkspaceMember
from app.models.knowledge import Tag


class _FakeTagSession:
    def __init__(
        self,
        members: dict[tuple[uuid.UUID, uuid.UUID], WorkspaceMember],
        tags: list[Tag],
    ) -> None:
        self.members = members
        self.tags = tags

    def execute(self, stmt: Any) -> Any:
        sql = str(stmt.compile())
        params = stmt.compile().params

        if "FROM workspace_members" in sql:
            ws_id = params.get("workspace_id_1")
            user_id = params.get("user_id_1")
            member = self.members.get((ws_id, user_id)) if ws_id and user_id else None

            class _MemberRes:
                def scalar_one_or_none(self) -> Any:
                    return member

            return _MemberRes()

        if "FROM tags" in sql:
            ws_id = params.get("workspace_id_1")
            limit = int(params.get("param_1", 100))
            offset = int(params.get("param_2", 0))
            filtered = [t for t in self.tags if t.workspace_id == ws_id]
            filtered.sort(key=lambda t: (t.name.lower(), t.created_at))
            page = filtered[offset : offset + limit]

            class _Scalars:
                def all(self) -> list[Tag]:
                    return page

            class _TagRes:
                def scalars(self) -> _Scalars:
                    return _Scalars()

            return _TagRes()

        raise AssertionError(f"Unexpected SQL statement in _FakeTagSession: {sql}")


def _make_user(label: str) -> User:
    now = datetime.now(UTC)
    return User(
        id=uuid.uuid4(),
        clerk_user_id=f"user_{label}",
        email=f"{label}@example.com",
        full_name=label.title(),
        is_active=True,
        created_at=now,
        updated_at=now,
    )


def _build_env(*, empty: bool = False):
    settings = Settings(_env_file=None, app_env="test")
    now = datetime.now(UTC)
    owner = _make_user("owner")
    editor = _make_user("editor")
    viewer = _make_user("viewer")
    outsider = _make_user("outsider")

    ws_a = Workspace(
        id=uuid.uuid4(),
        name="Alpha",
        type=WorkspaceType.SHARED,
        owner_id=owner.id,
        created_at=now,
        updated_at=now,
    )
    ws_b = Workspace(
        id=uuid.uuid4(),
        name="Beta",
        type=WorkspaceType.PRIVATE,
        owner_id=outsider.id,
        created_at=now,
        updated_at=now,
    )
    members = {
        (ws_a.id, owner.id): WorkspaceMember(
            workspace_id=ws_a.id, user_id=owner.id, role=WorkspaceRole.OWNER, joined_at=now
        ),
        (ws_a.id, editor.id): WorkspaceMember(
            workspace_id=ws_a.id, user_id=editor.id, role=WorkspaceRole.EDITOR, joined_at=now
        ),
        (ws_a.id, viewer.id): WorkspaceMember(
            workspace_id=ws_a.id, user_id=viewer.id, role=WorkspaceRole.VIEWER, joined_at=now
        ),
        (ws_b.id, outsider.id): WorkspaceMember(
            workspace_id=ws_b.id, user_id=outsider.id, role=WorkspaceRole.OWNER, joined_at=now
        ),
    }

    tags: list[Tag] = []
    if not empty:
        tags = [
            Tag(
                id=uuid.uuid4(),
                workspace_id=ws_a.id,
                name="Zeta",
                created_at=now + timedelta(seconds=1),
                updated_at=now + timedelta(seconds=1),
            ),
            Tag(
                id=uuid.uuid4(),
                workspace_id=ws_a.id,
                name="alpha",
                created_at=now + timedelta(seconds=2),
                updated_at=now + timedelta(seconds=2),
            ),
            Tag(
                id=uuid.uuid4(),
                workspace_id=ws_a.id,
                name="Beta",
                created_at=now + timedelta(seconds=3),
                updated_at=now + timedelta(seconds=3),
            ),
            Tag(
                id=uuid.uuid4(),
                workspace_id=ws_b.id,
                name="SecretOtherWorkspace",
                created_at=now,
                updated_at=now,
            ),
        ]

    state = {"user": viewer}
    app = create_app(settings_override=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_db] = lambda: _FakeTagSession(members, tags)
    app.dependency_overrides[get_current_user] = lambda: state["user"]

    return (
        TestClient(app),
        state,
        ws_a.id,
        ws_b.id,
        {
            "owner": owner,
            "editor": editor,
            "viewer": viewer,
            "outsider": outsider,
        },
    )


def test_list_tags_rbac_isolation_and_ordering() -> None:
    client, state, ws_a, ws_b, users = _build_env()

    # Outsider cannot read workspace A tags.
    state["user"] = users["outsider"]
    assert client.get(f"/api/v1/workspaces/{ws_a}/tags").status_code == 403

    # Viewer, editor, and owner all succeed and receive case-insensitive sorted ws_a tags only.
    for role_key in ("viewer", "editor", "owner"):
        state["user"] = users[role_key]
        res = client.get(f"/api/v1/workspaces/{ws_a}/tags")
        assert res.status_code == 200
        body = res.json()
        assert [item["name"] for item in body] == ["alpha", "Beta", "Zeta"]
        assert all(item["workspace_id"] == str(ws_a) for item in body)

    # Outsider querying workspace B sees only workspace B tags.
    state["user"] = users["outsider"]
    ws_b_res = client.get(f"/api/v1/workspaces/{ws_b}/tags")
    assert ws_b_res.status_code == 200
    assert [item["name"] for item in ws_b_res.json()] == ["SecretOtherWorkspace"]


def test_list_tags_pagination_validation_and_empty_workspace() -> None:
    client, state, ws_a, _ws_b, users = _build_env()
    state["user"] = users["viewer"]

    page = client.get(f"/api/v1/workspaces/{ws_a}/tags", params={"limit": 2, "offset": 1})
    assert page.status_code == 200
    assert [item["name"] for item in page.json()] == ["Beta", "Zeta"]

    assert client.get(f"/api/v1/workspaces/{ws_a}/tags", params={"limit": 201}).status_code == 422
    assert client.get(f"/api/v1/workspaces/{ws_a}/tags", params={"offset": -1}).status_code == 422

    empty_client, empty_state, empty_ws, _ws_b2, empty_users = _build_env(empty=True)
    empty_state["user"] = empty_users["viewer"]
    empty_res = empty_client.get(f"/api/v1/workspaces/{empty_ws}/tags")
    assert empty_res.status_code == 200
    assert empty_res.json() == []
