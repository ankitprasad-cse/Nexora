"""Tests for atomic Clerk webhook idempotency, concurrency, restarts, and event ordering.

Note: These tests exercise ``AuthSyncService`` and the FastAPI route against an in-memory
transactional store simulating PostgreSQL ``ON CONFLICT (provider, event_id) DO NOTHING``
and commit/rollback semantics. Run live PostgreSQL/Neon concurrency tests locally via pytest.
"""

from __future__ import annotations

import copy
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.core.config import Settings, get_settings
from app.main import create_app
from app.models.enums import WorkspaceType
from app.models.identity import User, Workspace, WorkspaceMember
from app.services.auth_service import AuthSyncService


class _AtomicDbState:
    """Thread-safe committed state simulating durable PostgreSQL tables across restarts."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.events: set[tuple[str, str]] = set()
        self.users_by_clerk_id: dict[str, User] = {}
        self.workspaces: dict[uuid.UUID, Workspace] = {}
        self.audit_count: int = 0


class _TxSession:
    """Per-request transaction staging webhook claims and user changes atomically."""

    def __init__(self, db: _AtomicDbState) -> None:
        self.db = db
        self.staged_events: set[tuple[str, str]] = set()
        self.staged_users: dict[str, User] = {}
        self.staged_workspaces: dict[uuid.UUID, Workspace] = {}
        self.staged_audits: int = 0

    def commit(self) -> None:
        with self.db.lock:
            for key in self.staged_events:
                if key in self.db.events:
                    raise RuntimeError("Unexpected conflict on commit")
            self.db.events.update(self.staged_events)
            for clerk_id, user in self.staged_users.items():
                self.db.users_by_clerk_id[clerk_id] = copy.deepcopy(user)
            for ws_id, ws in self.staged_workspaces.items():
                self.db.workspaces[ws_id] = copy.deepcopy(ws)
            self.db.audit_count += self.staged_audits
        self.rollback()

    def rollback(self) -> None:
        self.staged_events.clear()
        self.staged_users.clear()
        self.staged_workspaces.clear()
        self.staged_audits = 0

    def refresh(self, _obj: Any) -> None:
        pass

    def close(self) -> None:
        self.rollback()


class _TxWebhookEventRepo:
    def __init__(self, session: _TxSession) -> None:
        self.session = session

    def claim_event(
        self,
        *,
        provider: str,
        event_id: str,
        event_type: str,
        event_occurred_at: datetime | None,
    ) -> bool:
        del event_type, event_occurred_at
        key = (provider.strip().lower(), event_id.strip())
        with self.session.db.lock:
            if key in self.session.db.events or key in self.session.staged_events:
                return False
            self.session.staged_events.add(key)
            return True


class _TxUserRepo:
    def __init__(self, session: _TxSession) -> None:
        self.session = session

    def _get(self, clerk_user_id: str) -> User | None:
        if clerk_user_id in self.session.staged_users:
            return self.session.staged_users[clerk_user_id]
        with self.session.db.lock:
            existing = self.session.db.users_by_clerk_id.get(clerk_user_id)
            if existing is None:
                return None
            cloned = copy.deepcopy(existing)
        self.session.staged_users[clerk_user_id] = cloned
        return cloned

    def get_by_clerk_id(self, clerk_user_id: str) -> User | None:
        return self._get(clerk_user_id)

    def get_by_clerk_id_for_update(self, clerk_user_id: str) -> User | None:
        return self._get(clerk_user_id)

    def create_user(
        self,
        *,
        clerk_user_id: str,
        email: str,
        full_name: str | None = None,
        avatar_url: str | None = None,
        clerk_updated_at: datetime | None = None,
    ) -> User:
        now = datetime.now(UTC)
        user = User(
            id=uuid.uuid4(),
            clerk_user_id=clerk_user_id,
            email=email.strip().lower(),
            full_name=full_name,
            avatar_url=avatar_url,
            clerk_updated_at=clerk_updated_at,
            is_active=True,
            created_at=now,
            updated_at=now,
        )
        self.session.staged_users[clerk_user_id] = user
        return user


class _TxWorkspaceRepo:
    def __init__(self, session: _TxSession) -> None:
        self.session = session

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
            role="owner",  # type: ignore[arg-type]
            joined_at=now,
        )
        self.session.staged_workspaces[ws.id] = ws
        return ws, mem


class _TxAuditRepo:
    def __init__(self, session: _TxSession) -> None:
        self.session = session

    def record(self, **_kwargs: Any) -> None:
        self.session.staged_audits += 1


def _build_service(db: _AtomicDbState) -> tuple[AuthSyncService, _TxSession]:
    tx = _TxSession(db)
    svc = AuthSyncService(
        session=tx,  # type: ignore[arg-type]
        settings=Settings(_env_file=None, app_env="test"),
    )
    svc.webhook_events = _TxWebhookEventRepo(tx)  # type: ignore[assignment]
    svc.users = _TxUserRepo(tx)  # type: ignore[assignment]
    svc.workspaces = _TxWorkspaceRepo(tx)  # type: ignore[assignment]
    svc.audit = _TxAuditRepo(tx)  # type: ignore[assignment]
    return svc, tx


def _user_event(
    event_type: str,
    *,
    clerk_id: str = "user_clerk_1",
    email: str = "alice@example.edu",
    first_name: str = "Alice",
    last_name: str = "One",
    updated_at_ms: int = 1735000100000,
    include_avatar: bool = True,
    image_url: str | None = "https://cdn.example/a.png",
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": clerk_id,
        "first_name": first_name,
        "last_name": last_name,
        "primary_email_address_id": "em_1",
        "email_addresses": [{"id": "em_1", "email_address": email}],
        "updated_at": updated_at_ms,
    }
    if include_avatar:
        data["image_url"] = image_url
    return {"type": event_type, "data": data}


def test_duplicate_deliveries_and_restart_retry_are_ignored() -> None:
    db = _AtomicDbState()

    svc1, _ = _build_service(db)
    first = svc1.process_clerk_webhook(_user_event("user.created"), event_id="msg_create_1")
    assert first == "user_created"
    assert len(db.users_by_clerk_id) == 1
    assert len(db.workspaces) == 1

    # Duplicate retry on same service instance
    second = svc1.process_clerk_webhook(_user_event("user.created"), event_id="msg_create_1")
    assert second == "duplicate_ignored"
    assert len(db.workspaces) == 1

    # Simulated application restart: fresh service instance reading durable DB state
    svc_after_restart, _ = _build_service(db)
    third = svc_after_restart.process_clerk_webhook(
        _user_event("user.created"), event_id="msg_create_1"
    )
    assert third == "duplicate_ignored"
    assert len(db.users_by_clerk_id) == 1
    assert len(db.workspaces) == 1


def test_concurrent_duplicate_deliveries_apply_exactly_once() -> None:
    db = _AtomicDbState()

    def _deliver(_idx: int) -> str:
        svc, _ = _build_service(db)
        return svc.process_clerk_webhook(_user_event("user.created"), event_id="msg_race_1")

    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(_deliver, range(6)))

    assert outcomes.count("user_created") == 1
    assert outcomes.count("duplicate_ignored") == 5
    assert len(db.users_by_clerk_id) == 1
    assert len(db.workspaces) == 1


def test_out_of_order_profile_updates_and_missing_avatar_url() -> None:
    db = _AtomicDbState()
    svc, _ = _build_service(db)

    # Create at t=100
    assert (
        svc.process_clerk_webhook(
            _user_event("user.created", first_name="Alice", updated_at_ms=1735000100000),
            event_id="msg_t100",
        )
        == "user_created"
    )

    # Newer update at t=300 arrives first
    assert (
        svc.process_clerk_webhook(
            _user_event(
                "user.updated",
                first_name="Alicia",
                image_url="https://cdn.example/new.png",
                updated_at_ms=1735000300000,
            ),
            event_id="msg_t300",
        )
        == "user_updated"
    )

    # Older update at t=200 arrives late -> rejected as stale
    assert (
        svc.process_clerk_webhook(
            _user_event(
                "user.updated",
                first_name="StaleAlice",
                image_url="https://cdn.example/old.png",
                updated_at_ms=1735000200000,
            ),
            event_id="msg_t200",
        )
        == "stale_event_ignored"
    )
    user = db.users_by_clerk_id["user_clerk_1"]
    assert user.full_name == "Alicia One"
    assert user.avatar_url == "https://cdn.example/new.png"

    # Newer update omitting image_url preserves existing avatar_url
    assert (
        svc.process_clerk_webhook(
            _user_event(
                "user.updated",
                first_name="Alicia",
                last_name="Two",
                include_avatar=False,
                updated_at_ms=1735000400000,
            ),
            event_id="msg_t400",
        )
        == "user_updated"
    )
    user = db.users_by_clerk_id["user_clerk_1"]
    assert user.full_name == "Alicia Two"
    assert user.avatar_url == "https://cdn.example/new.png"


def test_delayed_user_created_does_not_overwrite_existing_user() -> None:
    db = _AtomicDbState()
    svc, _ = _build_service(db)

    assert (
        svc.process_clerk_webhook(
            _user_event(
                "user.updated",
                first_name="Updated",
                last_name="Name",
                image_url="https://cdn.example/latest.png",
                updated_at_ms=1735000500000,
            ),
            event_id="msg_newer_update",
        )
        == "user_created"
    )

    assert (
        svc.process_clerk_webhook(
            _user_event(
                "user.created",
                first_name="Original",
                last_name="Old",
                image_url="https://cdn.example/initial.png",
                updated_at_ms=1735000100000,
            ),
            event_id="msg_delayed_create",
        )
        == "user_already_exists"
    )
    user = db.users_by_clerk_id["user_clerk_1"]
    assert user.full_name == "Updated Name"
    assert user.avatar_url == "https://cdn.example/latest.png"


def test_failed_processing_rolls_back_event_claim_allowing_retry() -> None:
    db = _AtomicDbState()
    svc, _ = _build_service(db)

    def _boom(**_kwargs: Any) -> str:
        raise RuntimeError("transient DB failure")

    with patch.object(svc, "_apply_clerk_event", side_effect=_boom):
        try:
            svc.process_clerk_webhook(_user_event("user.created"), event_id="msg_retry_1")
        except RuntimeError:
            pass
        else:
            raise AssertionError("Expected transient failure to propagate")

    # Neither event claim nor user persisted after rollback
    assert ("clerk", "msg_retry_1") not in db.events
    assert "user_clerk_1" not in db.users_by_clerk_id

    # Legitimate Svix retry with the same svix-id succeeds cleanly
    outcome = svc.process_clerk_webhook(_user_event("user.created"), event_id="msg_retry_1")
    assert outcome == "user_created"
    assert ("clerk", "msg_retry_1") in db.events
    assert "user_clerk_1" in db.users_by_clerk_id


def test_webhook_http_endpoint_returns_200_for_duplicate_svix_id() -> None:
    settings = Settings(
        _env_file=None,
        app_env="test",
        cors_origins="http://localhost:5173",
        database_url="postgresql+psycopg://u:p@localhost/test",
        clerk_webhook_signing_secret="whsec_test_secret_123",
    )
    app = create_app(settings_override=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    db = _AtomicDbState()

    def _fake_factory():
        svc, tx = _build_service(db)
        return tx

    payload = _user_event("user.created")
    with (
        patch("app.api.v1.endpoints.webhooks.verify_clerk_webhook_payload", return_value=payload),
        patch("app.api.v1.endpoints.webhooks.get_session_factory", return_value=_fake_factory),
        patch(
            "app.api.v1.endpoints.webhooks.AuthSyncService",
            side_effect=lambda session, settings: _build_service(db)[0],
        ),
        TestClient(app) as client,
    ):
        headers = {
            "svix-id": "msg_http_dup_1",
            "svix-timestamp": "1735000100",
            "svix-signature": "v1,sig",
        }
        r1 = client.post("/api/v1/webhooks/clerk", json=payload, headers=headers)
        r2 = client.post("/api/v1/webhooks/clerk", json=payload, headers=headers)

    assert r1.status_code == 200 and r1.json()["outcome"] == "user_created"
    assert r2.status_code == 200 and r2.json()["outcome"] == "duplicate_ignored"
