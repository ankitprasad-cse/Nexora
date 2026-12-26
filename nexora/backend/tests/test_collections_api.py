"""API, RBAC, validation, and transactional delete+audit tests for Collections CRUD."""

from __future__ import annotations

import threading
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi.testclient import TestClient

from app.api.deps import get_collection_service, get_current_user, get_db
from app.core.config import Settings, get_settings
from app.core.exceptions import ConflictError
from app.main import create_app
from app.models.enums import WorkspaceRole, WorkspaceType
from app.models.identity import User, Workspace, WorkspaceMember
from app.models.knowledge import Collection
from app.services.collection_service import CollectionService


class _FakeMemberSession:
    def __init__(self, members: dict[tuple[uuid.UUID, uuid.UUID], WorkspaceMember]) -> None:
        self.members = members

    def execute(self, stmt: Any) -> Any:
        params = stmt.compile().params
        ws_id = params.get("workspace_id_1")
        user_id = params.get("user_id_1")
        member = self.members.get((ws_id, user_id)) if ws_id and user_id else None

        class _Res:
            def scalar_one_or_none(self) -> Any:
                return member

        return _Res()


class _FakeSession:
    def __init__(self, *, fail_on_commit: bool = False) -> None:
        self.fail_on_commit = fail_on_commit
        self.committed = False
        self.rolled_back = False

    def commit(self) -> None:
        if self.fail_on_commit:
            raise RuntimeError("Simulated database commit failure")
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True

    def refresh(self, obj: Any) -> None:
        now = datetime.now(UTC)
        if getattr(obj, "created_at", None) is None:
            obj.created_at = now
        if getattr(obj, "updated_at", None) is None:
            obj.updated_at = now


class _FakeWorkspaceRepo:
    def __init__(
        self,
        workspaces: dict[uuid.UUID, Workspace],
        lock_log: list[tuple[str, uuid.UUID]] | None = None,
    ) -> None:
        self.workspaces = workspaces
        self.lock_log = lock_log if lock_log is not None else []

    def get_by_id_for_update(self, workspace_id: uuid.UUID) -> Workspace | None:
        self.lock_log.append(("workspace", workspace_id))
        return self.workspaces.get(workspace_id)


class _FakeCollectionRepo:
    def __init__(
        self,
        store: dict[uuid.UUID, Collection],
        doc_counts: dict[uuid.UUID, int],
        lock_log: list[tuple[str, uuid.UUID]] | None = None,
    ) -> None:
        self.store = store
        self.doc_counts = doc_counts
        self.lock_log = lock_log if lock_log is not None else []
        self.pending_deletes: list[uuid.UUID] = []

    def get_by_id_for_update(
        self,
        *,
        collection_id: uuid.UUID,
        workspace_id: uuid.UUID,
    ) -> Collection | None:
        self.lock_log.append(("collection", collection_id))
        col = self.store.get(collection_id)
        if col is None or col.workspace_id != workspace_id:
            return None
        return col

    def get_by_name_in_workspace(
        self,
        *,
        workspace_id: uuid.UUID,
        name: str,
        exclude_id: uuid.UUID | None = None,
    ) -> Collection | None:
        self.lock_log.append(("check_name", workspace_id))
        target = name.strip().lower()
        for col in self.store.values():
            if col.workspace_id != workspace_id:
                continue
            if exclude_id is not None and col.id == exclude_id:
                continue
            if col.name.strip().lower() == target:
                return col
        return None

    def list_with_document_counts(
        self,
        *,
        workspace_id: uuid.UUID,
        limit: int = 50,
        offset: int = 0,
    ) -> list[tuple[Collection, int]]:
        rows = [col for col in self.store.values() if col.workspace_id == workspace_id]
        rows.sort(key=lambda c: (c.name.lower(), c.created_at))
        sliced = rows[offset : offset + limit]
        return [(col, self.doc_counts.get(col.id, 0)) for col in sliced]

    def get_with_document_count(
        self,
        *,
        workspace_id: uuid.UUID,
        collection_id: uuid.UUID,
    ) -> tuple[Collection, int] | None:
        col = self.store.get(collection_id)
        if col is None or col.workspace_id != workspace_id:
            return None
        return (col, self.doc_counts.get(col.id, 0))

    def add(self, col: Collection) -> Collection:
        now = datetime.now(UTC)
        if getattr(col, "id", None) is None:
            col.id = uuid.uuid4()
        if getattr(col, "created_at", None) is None:
            col.created_at = now
        if getattr(col, "updated_at", None) is None:
            col.updated_at = now
        self.store[col.id] = col
        return col

    def delete(self, col: Collection) -> None:
        self.pending_deletes.append(col.id)


class _FakeAuditRepo:
    def __init__(self, *, fail_on_record: bool = False) -> None:
        self.fail_on_record = fail_on_record
        self.events: list[dict[str, Any]] = []

    def record(
        self,
        *,
        workspace_id: uuid.UUID,
        actor_user_id: uuid.UUID | None,
        action: str,
        resource_type: str,
        resource_id: uuid.UUID | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self.fail_on_record:
            raise RuntimeError("Simulated audit write failure")
        event = {
            "workspace_id": workspace_id,
            "actor_user_id": actor_user_id,
            "action": action,
            "resource_type": resource_type,
            "resource_id": resource_id,
            "metadata": metadata or {},
        }
        self.events.append(event)
        return event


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


def _build_env(
    *,
    fail_on_commit: bool = False,
    fail_on_audit: bool = False,
    raise_server_exceptions: bool = True,
):
    settings = Settings(_env_file=None, app_env="test")
    owner = _make_user("owner")
    editor = _make_user("editor")
    viewer = _make_user("viewer")
    outsider = _make_user("outsider")
    now = datetime.now(UTC)

    ws_a = Workspace(
        id=uuid.uuid4(),
        name="Workspace A",
        type=WorkspaceType.SHARED,
        owner_id=owner.id,
        created_at=now,
        updated_at=now,
    )
    ws_b = Workspace(
        id=uuid.uuid4(),
        name="Workspace B",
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

    foreign_col = Collection(
        id=uuid.uuid4(),
        workspace_id=ws_b.id,
        name="Secret Foreign Collection",
        description="Belongs to workspace B",
        created_at=now,
        updated_at=now,
    )
    store: dict[uuid.UUID, Collection] = {foreign_col.id: foreign_col}
    doc_counts: dict[uuid.UUID, int] = {foreign_col.id: 3}
    lock_log: list[tuple[str, uuid.UUID]] = []
    session = _FakeSession(fail_on_commit=fail_on_commit)
    ws_repo = _FakeWorkspaceRepo({ws_a.id: ws_a, ws_b.id: ws_b}, lock_log=lock_log)
    repo = _FakeCollectionRepo(store, doc_counts, lock_log=lock_log)
    audit = _FakeAuditRepo(fail_on_record=fail_on_audit)

    service = CollectionService(session=session, settings=settings)  # type: ignore[arg-type]
    service.workspaces = ws_repo  # type: ignore[assignment]
    service.collections = repo  # type: ignore[assignment]
    service.audit = audit  # type: ignore[assignment]

    state = {"user": owner}
    app = create_app(settings_override=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_db] = lambda: _FakeMemberSession(members)
    app.dependency_overrides[get_current_user] = lambda: state["user"]
    app.dependency_overrides[get_collection_service] = lambda: service

    return (
        TestClient(app, raise_server_exceptions=raise_server_exceptions),
        state,
        ws_a.id,
        ws_b.id,
        foreign_col.id,
        session,
        repo,
        audit,
        {
            "owner": owner,
            "editor": editor,
            "viewer": viewer,
            "outsider": outsider,
        },
    )


def test_collections_rbac_crud_duplicate_and_mass_assignment() -> None:
    client, state, ws_a, _ws_b, foreign_id, session, repo, audit, users = _build_env()
    base = f"/api/v1/workspaces/{ws_a}/collections"

    # Outsider denied on every route.
    state["user"] = users["outsider"]
    assert client.get(base).status_code == 403
    assert client.post(base, json={"name": "Nope"}).status_code == 403

    # Viewer can read, cannot create/update/delete.
    state["user"] = users["viewer"]
    assert client.get(base).status_code == 200
    assert client.post(base, json={"name": "Blocked"}).status_code == 403

    # Mass assignment (workspace_id in body) rejected with 422.
    state["user"] = users["editor"]
    bad = client.post(base, json={"name": "Research", "workspace_id": str(ws_a)})
    assert bad.status_code == 422

    # Editor creates a collection and cannot delete it.
    created = client.post(base, json={"name": "Research Papers", "description": "  Core AI  "})
    assert created.status_code == 201
    col = created.json()
    assert col["workspace_id"] == str(ws_a)
    assert col["name"] == "Research Papers"
    assert col["description"] == "Core AI"
    assert col["document_count"] == 0

    # Case-insensitive duplicate name rejected with 409.
    dup = client.post(base, json={"name": "research papers"})
    assert dup.status_code == 409
    assert dup.json()["code"] == "COLLECTION_NAME_CONFLICT"

    # Foreign collection ID returns 404 (no existence leak).
    assert client.get(f"{base}/{foreign_id}").status_code == 404
    assert client.patch(f"{base}/{foreign_id}", json={"name": "Steal"}).status_code == 404

    # Explicit null name rejected with 422; null description clears description.
    assert client.patch(f"{base}/{col['id']}", json={"name": None}).status_code == 422
    patched = client.patch(f"{base}/{col['id']}", json={"description": None})
    assert patched.status_code == 200
    assert patched.json()["description"] is None

    # Viewer & Editor cannot delete; Owner deletes atomically with audit event.
    state["user"] = users["viewer"]
    assert client.delete(f"{base}/{col['id']}").status_code == 403
    state["user"] = users["editor"]
    assert client.delete(f"{base}/{col['id']}").status_code == 403

    state["user"] = users["owner"]
    deleted = client.delete(f"{base}/{col['id']}")
    assert deleted.status_code == 204
    assert session.committed is True
    assert uuid.UUID(col["id"]) in repo.pending_deletes
    assert any(
        ev["action"] == "collection.deleted" and str(ev["resource_id"]) == col["id"]
        for ev in audit.events
    )


def test_collection_delete_rolls_back_when_audit_or_commit_fails() -> None:
    # 1. Audit failure prevents delete and triggers rollback.
    client_a, _state_a, ws_a, _ws_b, _fid, sess_a, repo_a, _audit_a, _users_a = _build_env(
        fail_on_audit=True,
        raise_server_exceptions=False,
    )
    created_a = Collection(
        id=uuid.uuid4(),
        workspace_id=ws_a,
        name="Protected A",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    repo_a.store[created_a.id] = created_a
    res_a = client_a.delete(f"/api/v1/workspaces/{ws_a}/collections/{created_a.id}")
    assert res_a.status_code == 500
    assert sess_a.rolled_back is True
    assert sess_a.committed is False
    assert repo_a.pending_deletes == []

    # 2. Commit failure rolls back both collection deletion and audit entry.
    client_b, _state_b, ws_b, _ws_b2, _fid2, sess_b, _repo_b, _audit_b, _users_b = _build_env(
        fail_on_commit=True,
        raise_server_exceptions=False,
    )
    created_b = Collection(
        id=uuid.uuid4(),
        workspace_id=ws_b,
        name="Protected B",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    _repo_b.store[created_b.id] = created_b
    res_b = client_b.delete(f"/api/v1/workspaces/{ws_b}/collections/{created_b.id}")
    assert res_b.status_code == 500
    assert sess_b.rolled_back is True
    assert sess_b.committed is False


class _LockedDatabase:
    """In-memory transactional DB simulator modeling PostgreSQL FOR UPDATE row locks."""

    def __init__(self, workspace: Workspace) -> None:
        self.workspaces: dict[uuid.UUID, Workspace] = {workspace.id: workspace}
        self.collections: dict[uuid.UUID, Collection] = {}
        self.audit_events: list[dict[str, Any]] = []
        self.ws_locks: dict[uuid.UUID, threading.Lock] = {workspace.id: threading.Lock()}
        self.col_locks: dict[uuid.UUID, threading.Lock] = {}
        self.meta_lock = threading.Lock()
        self.trace_log: list[tuple[str, str, uuid.UUID]] = []

    def col_lock(self, col_id: uuid.UUID) -> threading.Lock:
        with self.meta_lock:
            return self.col_locks.setdefault(col_id, threading.Lock())

    def snapshot_collections(self) -> dict[uuid.UUID, Collection]:
        with self.meta_lock:
            return {
                cid: Collection(
                    id=c.id,
                    workspace_id=c.workspace_id,
                    name=c.name,
                    description=c.description,
                    created_at=c.created_at,
                    updated_at=c.updated_at,
                )
                for cid, c in self.collections.items()
            }


class _TxSession:
    def __init__(self, db: _LockedDatabase, thread_label: str) -> None:
        self.db = db
        self.label = thread_label
        self.held_locks: list[threading.Lock] = []
        self.staged_inserts: dict[uuid.UUID, Collection] = {}
        self.staged_updates: dict[uuid.UUID, Collection] = {}
        self.staged_deletes: set[uuid.UUID] = set()
        self.staged_audits: list[dict[str, Any]] = []
        self.committed = False
        self.rolled_back = False

    def acquire(self, kind: str, entity_id: uuid.UUID, lock: threading.Lock) -> None:
        self.db.trace_log.append((self.label, kind, entity_id))
        lock.acquire()
        self.held_locks.append(lock)

    def _release_all(self) -> None:
        while self.held_locks:
            self.held_locks.pop().release()

    def commit(self) -> None:
        try:
            with self.db.meta_lock:
                for cid, col in self.staged_inserts.items():
                    self.db.collections[cid] = col
                for cid, col in self.staged_updates.items():
                    self.db.collections[cid] = col
                for cid in self.staged_deletes:
                    self.db.collections.pop(cid, None)
                self.db.audit_events.extend(self.staged_audits)
            self.staged_inserts.clear()
            self.staged_updates.clear()
            self.staged_deletes.clear()
            self.staged_audits.clear()
            self.committed = True
        finally:
            self._release_all()

    def rollback(self) -> None:
        self.staged_inserts.clear()
        self.staged_updates.clear()
        self.staged_deletes.clear()
        self.staged_audits.clear()
        self.rolled_back = True
        self._release_all()

    def refresh(self, obj: Any) -> None:
        now = datetime.now(UTC)
        if getattr(obj, "created_at", None) is None:
            obj.created_at = now
        if getattr(obj, "updated_at", None) is None:
            obj.updated_at = now


def _make_locked_service(
    db: _LockedDatabase,
    label: str,
    *,
    pause_after_check: bool = False,
) -> tuple[CollectionService, _TxSession]:
    settings = Settings(_env_file=None, app_env="test")
    session = _TxSession(db, label)

    class _WsRepo:
        def get_by_id_for_update(self, workspace_id: uuid.UUID) -> Workspace | None:
            lock = db.ws_locks.get(workspace_id)
            if lock is None:
                return None
            session.acquire("workspace", workspace_id, lock)
            return db.workspaces.get(workspace_id)

    class _ColRepo:
        def get_by_id_for_update(
            self,
            *,
            collection_id: uuid.UUID,
            workspace_id: uuid.UUID,
        ) -> Collection | None:
            session.acquire("collection", collection_id, db.col_lock(collection_id))
            col = db.snapshot_collections().get(collection_id)
            if col is None or col.workspace_id != workspace_id:
                return None
            session.staged_updates[col.id] = col
            return col

        def get_by_name_in_workspace(
            self,
            *,
            workspace_id: uuid.UUID,
            name: str,
            exclude_id: uuid.UUID | None = None,
        ) -> Collection | None:
            db.trace_log.append((label, "check_name", workspace_id))
            target = name.strip().lower()
            snapshot = db.snapshot_collections()
            found: Collection | None = None
            for col in snapshot.values():
                if col.workspace_id != workspace_id:
                    continue
                if exclude_id is not None and col.id == exclude_id:
                    continue
                if col.name.strip().lower() == target:
                    found = col
                    break
            if pause_after_check:
                time.sleep(0.03)
            return found

        def get_with_document_count(
            self,
            *,
            workspace_id: uuid.UUID,
            collection_id: uuid.UUID,
        ) -> tuple[Collection, int] | None:
            col = db.snapshot_collections().get(collection_id)
            if col is None or col.workspace_id != workspace_id:
                return None
            return (col, 0)

        def add(self, col: Collection) -> Collection:
            now = datetime.now(UTC)
            if getattr(col, "id", None) is None:
                col.id = uuid.uuid4()
            if getattr(col, "created_at", None) is None:
                col.created_at = now
            if getattr(col, "updated_at", None) is None:
                col.updated_at = now
            session.staged_inserts[col.id] = col
            return col

        def delete(self, col: Collection) -> None:
            session.staged_deletes.add(col.id)

    class _AuditRepo:
        def record(
            self,
            *,
            workspace_id: uuid.UUID,
            actor_user_id: uuid.UUID | None,
            action: str,
            resource_type: str,
            resource_id: uuid.UUID | None = None,
            metadata: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            event = {
                "workspace_id": workspace_id,
                "actor_user_id": actor_user_id,
                "action": action,
                "resource_type": resource_type,
                "resource_id": resource_id,
                "metadata": metadata or {},
            }
            session.staged_audits.append(event)
            return event

    service = CollectionService(session=session, settings=settings)  # type: ignore[arg-type]
    service.workspaces = _WsRepo()  # type: ignore[assignment]
    service.collections = _ColRepo()  # type: ignore[assignment]
    service.audit = _AuditRepo()  # type: ignore[assignment]
    return service, session


def test_collection_lock_order_and_missing_workspace_returns_404() -> None:
    now = datetime.now(UTC)
    actor = _make_user("editor")
    ws = Workspace(
        id=uuid.uuid4(),
        name="Ordered WS",
        type=WorkspaceType.SHARED,
        owner_id=actor.id,
        created_at=now,
        updated_at=now,
    )
    db = _LockedDatabase(ws)
    svc, _sess = _make_locked_service(db, "t1")

    created = svc.create_collection(workspace_id=ws.id, actor=actor, name="Notes")
    events_create = [kind for lbl, kind, _ in db.trace_log if lbl == "t1"]
    assert events_create == ["workspace", "check_name"]

    db.trace_log.clear()
    svc.update_collection(
        workspace_id=ws.id,
        collection_id=created.id,
        actor=actor,
        name="Notes Renamed",
        update_name=True,
    )
    events_update = [kind for lbl, kind, _ in db.trace_log if lbl == "t1"]
    assert events_update == ["workspace", "collection", "check_name"]

    db.trace_log.clear()
    svc.delete_collection(workspace_id=ws.id, collection_id=created.id, actor=actor)
    events_delete = [kind for lbl, kind, _ in db.trace_log if lbl == "t1"]
    assert events_delete == ["workspace", "collection"]

    # Missing workspace returns 404 without writing collections or audits.
    test_settings = Settings(_env_file=None, app_env="test")
    _client, _state, ws_a, _ws_b, _fid, sess, _repo, audit, _users = _build_env()
    svc_missing = CollectionService(
        session=sess,  # type: ignore[arg-type]
        settings=test_settings,
    )
    svc_missing.workspaces = _FakeWorkspaceRepo({})  # type: ignore[assignment]
    app = create_app(settings_override=test_settings)
    app.dependency_overrides[get_settings] = lambda: test_settings
    app.dependency_overrides[get_db] = lambda: _FakeMemberSession(
        {
            (ws_a, actor.id): WorkspaceMember(
                workspace_id=ws_a, user_id=actor.id, role=WorkspaceRole.OWNER, joined_at=now
            )
        }
    )
    app.dependency_overrides[get_current_user] = lambda: actor
    app.dependency_overrides[get_collection_service] = lambda: svc_missing
    missing_client = TestClient(app)
    res_post = missing_client.post(
        f"/api/v1/workspaces/{ws_a}/collections",
        json={"name": "Ghost"},
    )
    assert res_post.status_code == 404
    res_patch = missing_client.patch(
        f"/api/v1/workspaces/{ws_a}/collections/{uuid.uuid4()}",
        json={"name": "Ghost"},
    )
    assert res_patch.status_code == 404
    assert audit.events == []
    assert sess.rolled_back is True


def test_concurrent_collection_create_case_insensitive_allows_only_one() -> None:
    now = datetime.now(UTC)
    actor = _make_user("editor")
    ws = Workspace(
        id=uuid.uuid4(),
        name="Shared WS",
        type=WorkspaceType.SHARED,
        owner_id=actor.id,
        created_at=now,
        updated_at=now,
    )
    db = _LockedDatabase(ws)
    barrier = threading.Barrier(2)
    outcomes: list[tuple[str, str]] = []
    sessions: list[_TxSession] = []
    outcomes_lock = threading.Lock()

    def _worker(label: str, name: str) -> None:
        svc, sess = _make_locked_service(db, label, pause_after_check=True)
        with outcomes_lock:
            sessions.append(sess)
        barrier.wait()
        try:
            svc.create_collection(workspace_id=ws.id, actor=actor, name=name)
            with outcomes_lock:
                outcomes.append((label, "created"))
        except ConflictError as exc:
            assert exc.code == "COLLECTION_NAME_CONFLICT"
            with outcomes_lock:
                outcomes.append((label, "conflict"))

    t1 = threading.Thread(target=_worker, args=("t1", "Research Papers"))
    t2 = threading.Thread(target=_worker, args=("t2", "research papers"))
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert sorted(status for _, status in outcomes) == ["conflict", "created"]
    assert len(db.collections) == 1
    assert sum(1 for ev in db.audit_events if ev["action"] == "collection.created") == 1
    assert sum(1 for s in sessions if s.committed) == 1
    assert sum(1 for s in sessions if s.rolled_back) == 1
    for lbl in ("t1", "t2"):
        seq = [kind for thread_lbl, kind, _ in db.trace_log if thread_lbl == lbl]
        assert seq == ["workspace", "check_name"]


def test_concurrent_collection_rename_case_insensitive_allows_only_one() -> None:
    now = datetime.now(UTC)
    actor = _make_user("editor")
    ws = Workspace(
        id=uuid.uuid4(),
        name="Shared WS",
        type=WorkspaceType.SHARED,
        owner_id=actor.id,
        created_at=now,
        updated_at=now,
    )
    db = _LockedDatabase(ws)
    col_a = Collection(
        id=uuid.uuid4(),
        workspace_id=ws.id,
        name="Alpha",
        created_at=now,
        updated_at=now,
    )
    col_b = Collection(
        id=uuid.uuid4(),
        workspace_id=ws.id,
        name="Beta",
        created_at=now,
        updated_at=now,
    )
    db.collections[col_a.id] = col_a
    db.collections[col_b.id] = col_b

    barrier = threading.Barrier(2)
    outcomes: list[tuple[str, str]] = []
    sessions: list[_TxSession] = []
    outcomes_lock = threading.Lock()

    def _worker(label: str, col_id: uuid.UUID, new_name: str) -> None:
        svc, sess = _make_locked_service(db, label, pause_after_check=True)
        with outcomes_lock:
            sessions.append(sess)
        barrier.wait()
        try:
            svc.update_collection(
                workspace_id=ws.id,
                collection_id=col_id,
                actor=actor,
                name=new_name,
                update_name=True,
            )
            with outcomes_lock:
                outcomes.append((label, "updated"))
        except ConflictError as exc:
            assert exc.code == "COLLECTION_NAME_CONFLICT"
            with outcomes_lock:
                outcomes.append((label, "conflict"))

    t1 = threading.Thread(target=_worker, args=("t1", col_a.id, "Target Name"))
    t2 = threading.Thread(target=_worker, args=("t2", col_b.id, "target name"))
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert sorted(status for _, status in outcomes) == ["conflict", "updated"]
    target_matches = [c for c in db.collections.values() if c.name.strip().lower() == "target name"]
    assert len(target_matches) == 1
    assert sum(1 for ev in db.audit_events if ev["action"] == "collection.updated") == 1
    assert sum(1 for s in sessions if s.committed) == 1
    assert sum(1 for s in sessions if s.rolled_back) == 1
    for lbl in ("t1", "t2"):
        seq = [kind for thread_lbl, kind, _ in db.trace_log if thread_lbl == lbl]
        assert seq == ["workspace", "collection", "check_name"]
