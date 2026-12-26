"""Phase 16 security, headers, origin-check, webhook streaming, and delete-order pytest suite."""

from __future__ import annotations

import inspect
import uuid
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from app.core.config import Settings, get_settings
from app.core.exceptions import AuthenticationError
from app.core.security import _enforce_cookie_origin_check
from app.main import create_app
from app.models.enums import DocumentFormat, WorkspaceRole
from app.services import document_service as doc_service_module
from app.services import r2_storage as r2_module


def _build_request(method: str, origin: str | None = None) -> Request:
    headers = []
    if origin is not None:
        headers.append((b"origin", origin.encode("utf-8")))
    scope = {
        "type": "http",
        "method": method,
        "path": "/api/v1/workspaces",
        "headers": headers,
        "query_string": b"",
    }
    return Request(scope)


def test_cookie_origin_check_rejects_even_when_allowlist_empty() -> None:
    settings = Settings(app_env="development", clerk_authorized_parties="")
    req = _build_request("POST", origin="https://attacker.example")
    with pytest.raises(AuthenticationError) as exc_info:
        _enforce_cookie_origin_check(req, settings)
    assert exc_info.value.code == "AUTH_ORIGIN_FORBIDDEN"


def test_security_and_cache_headers_on_api_routes() -> None:
    settings = Settings(app_env="test", ingestion_recovery_enabled=False)
    app = create_app(settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)

    health_resp = client.get("/api/v1/health")
    assert health_resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert health_resp.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"
    assert "X-Frame-Options" not in health_resp.headers

    # Unauthenticated protected route still gets Cache-Control: no-store.
    auth_resp = client.get("/api/v1/workspaces")
    assert auth_resp.status_code in {401, 503}
    assert auth_resp.headers.get("Cache-Control") == "no-store"


def test_webhook_oversized_rejected_before_svix_or_db(monkeypatch: pytest.MonkeyPatch) -> None:
    svix_called = False
    db_called = False

    def fake_svix(**_kwargs: object) -> dict[str, object]:
        nonlocal svix_called
        svix_called = True
        return {}

    def fake_factory(_settings: object) -> object:
        nonlocal db_called
        db_called = True
        return None

    monkeypatch.setattr("app.api.v1.endpoints.webhooks.verify_clerk_webhook_payload", fake_svix)
    monkeypatch.setattr("app.api.v1.endpoints.webhooks.get_session_factory", fake_factory)

    settings = Settings(
        app_env="test",
        ingestion_recovery_enabled=False,
        clerk_webhook_max_body_bytes=1024,
    )
    app = create_app(settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)
    resp = client.post(
        "/api/v1/webhooks/clerk",
        content=b"x" * 2048,
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 413
    assert resp.json()["code"] == "PAYLOAD_TOO_LARGE"
    assert svix_called is False
    assert db_called is False


def test_webhook_rate_limit_isolated_from_invitations() -> None:
    settings = Settings(
        app_env="test",
        ingestion_recovery_enabled=False,
        rate_limit_webhook_ip_limit=2,
        rate_limit_webhook_global_limit=2,
        rate_limit_webhook_max_keys=2,
        rate_limit_invite_user_limit=2,
        rate_limit_invite_ip_limit=2,
        rate_limit_invite_global_limit=2,
        rate_limit_invite_max_keys=2,
    )
    app = create_app(settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)
    # Exhaust Tier B2 webhook IP limit cleanly (returns 413/503/401, then 429).
    for _ in range(2):
        client.post("/api/v1/webhooks/clerk", content=b"{}")
    third = client.post("/api/v1/webhooks/clerk", content=b"{}")
    assert third.status_code == 429
    assert "Retry-After" in third.headers

    # Confirm Tier B1 invitation limiter inside app.state still has full quota.
    b1_stats = app.state.rate_limiters.tier_b1_invitations.snapshot_stats()
    assert b1_stats["global_count"] == 0
    assert (
        app.state.rate_limiters.check_invitation_accept(
            user_id="user-1",
            client_ip="127.0.0.1",
        ).allowed
        is True
    )


def test_r2_client_sets_explicit_connect_and_read_timeouts() -> None:
    source = inspect.getsource(r2_module._cached_s3_client)
    assert "connect_timeout=" in source
    assert "read_timeout=" in source
    assert '"max_attempts": 1' in source


def test_delete_document_rollback_never_deletes_r2_blob(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = MagicMock()
    session.commit.side_effect = RuntimeError("simulated DB failure")

    r2 = MagicMock()
    actor = MagicMock()
    actor.id = uuid.uuid4()
    ws_id = uuid.uuid4()
    doc_id = uuid.uuid4()

    doc = MagicMock()
    doc.id = doc_id
    doc.format = DocumentFormat.PDF
    doc.original_filename = "secret.pdf"
    doc.uploaded_by = actor.id
    doc.r2_object_key = "workspaces/w/docs/secret.pdf"

    ws_repo = MagicMock()
    ws_repo.get_by_id_for_update.return_value = MagicMock()
    monkeypatch.setattr(doc_service_module, "WorkspaceRepository", lambda _s: ws_repo)
    monkeypatch.setattr(doc_service_module, "capture_affected_edge_ids", lambda *_a, **_k: [])
    cleanup_result = MagicMock(edges_removed=0, edges_recalculated=0, nodes_removed=0)
    monkeypatch.setattr(
        doc_service_module,
        "run_post_provenance_cleanup",
        lambda *_a, **_k: cleanup_result,
    )

    service = doc_service_module.DocumentService(
        session=session,
        r2_storage=r2,
        settings=Settings(app_env="test"),
    )
    service._require_document = MagicMock(return_value=doc)  # type: ignore[method-assign]
    service.documents = MagicMock()
    service.jobs = MagicMock()
    service.audit = MagicMock()

    with pytest.raises(RuntimeError, match="simulated DB failure"):
        service.delete_document(
            workspace_id=ws_id,
            document_id=doc_id,
            actor=actor,
            actor_role=WorkspaceRole.OWNER,
        )

    session.rollback.assert_called_once()
    r2.delete_object.assert_not_called()


def test_delete_document_commits_before_r2_delete_and_preserves_lock_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    session = MagicMock()
    session.commit.side_effect = lambda: events.append("db.commit")

    r2 = MagicMock()
    r2.delete_object.side_effect = lambda _k: (events.append("r2.delete"), True)[1]

    actor = MagicMock()
    actor.id = uuid.uuid4()
    ws_id = uuid.uuid4()
    doc_id = uuid.uuid4()

    doc = MagicMock()
    doc.id = doc_id
    doc.format = DocumentFormat.TXT
    doc.original_filename = "notes.txt"
    doc.uploaded_by = actor.id
    doc.r2_object_key = "workspaces/w/docs/notes.txt"

    ws_repo = MagicMock()
    ws_repo.get_by_id_for_update.side_effect = lambda _id: (
        events.append("lock.workspace"),
        MagicMock(),
    )[1]
    monkeypatch.setattr(doc_service_module, "WorkspaceRepository", lambda _s: ws_repo)
    monkeypatch.setattr(doc_service_module, "capture_affected_edge_ids", lambda *_a, **_k: [])
    cleanup_result = MagicMock(edges_removed=0, edges_recalculated=0, nodes_removed=0)
    monkeypatch.setattr(
        doc_service_module,
        "run_post_provenance_cleanup",
        lambda *_a, **_k: cleanup_result,
    )

    service = doc_service_module.DocumentService(
        session=session,
        r2_storage=r2,
        settings=Settings(app_env="test"),
    )
    service._require_document = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda **_k: (events.append("lock.document"), doc)[1]
    )
    service.documents = MagicMock()
    service.jobs = MagicMock()
    service.jobs.get_active_for_document.side_effect = lambda **_k: (
        events.append("lock.job"),
        None,
    )[1]
    service.audit = MagicMock()

    service.delete_document(
        workspace_id=ws_id,
        document_id=doc_id,
        actor=actor,
        actor_role=WorkspaceRole.OWNER,
    )

    assert events == [
        "lock.workspace",
        "lock.document",
        "lock.job",
        "db.commit",
        "db.commit",
        "r2.delete",
        "db.commit",
    ]
