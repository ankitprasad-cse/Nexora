"""API and RBAC tests for Phase 9 authenticated Gemini status and OWNER-gated live probe."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.api.deps import get_ai_diagnostics_service, get_current_user, get_db
from app.core.config import Settings, get_settings
from app.main import create_app
from app.models.enums import WorkspaceRole, WorkspaceType
from app.models.identity import User, Workspace, WorkspaceMember
from app.services.ai_diagnostics_service import (
    AiDiagnosticsService,
    PerProcessProbeCooldown,
)
from app.services.gemini_core import GeminiServiceError
from app.services.gemini_generation_service import GeminiTextResult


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


class _FakeGenSvc:
    def __init__(self, neon_error: Exception | None = None) -> None:
        self.neon_error = neon_error

    def generate_text(self, _prompt: str, *, tier: str = "default", **_: Any) -> GeminiTextResult:
        if tier == "complex" and self.neon_error is not None:
            raise self.neon_error
        model = "gemini-4-neon" if tier == "complex" else "gemini-helium"
        return GeminiTextResult(text="OK", model=model, interaction_id="i_1", latency_ms=12)


class _FakeEmbSvc:
    def embed_query(self, _query: str) -> list[float]:
        return [1.0] + [0.0] * 1535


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


def _build_env(*, configured: bool = True, neon_error: Exception | None = None):
    settings = Settings(
        app_env="development",
        gemini_api_key=SecretStr("sk-test-secret-value") if configured else None,
        gemini_probe_cooldown_seconds=30,
    )
    owner = _make_user("owner")
    editor = _make_user("editor")
    viewer = _make_user("viewer")
    outsider = _make_user("outsider")

    now = datetime.now(UTC)
    ws = Workspace(
        id=uuid.uuid4(),
        name="Alpha",
        type=WorkspaceType.SHARED,
        owner_id=owner.id,
        created_at=now,
        updated_at=now,
    )
    members = {
        (ws.id, owner.id): WorkspaceMember(
            workspace_id=ws.id, user_id=owner.id, role=WorkspaceRole.OWNER, joined_at=now
        ),
        (ws.id, editor.id): WorkspaceMember(
            workspace_id=ws.id, user_id=editor.id, role=WorkspaceRole.EDITOR, joined_at=now
        ),
        (ws.id, viewer.id): WorkspaceMember(
            workspace_id=ws.id, user_id=viewer.id, role=WorkspaceRole.VIEWER, joined_at=now
        ),
    }

    cooldown = PerProcessProbeCooldown()
    diagnostics = AiDiagnosticsService(
        settings=settings,
        generation_service=_FakeGenSvc(neon_error=neon_error),  # type: ignore[arg-type]
        embedding_service=_FakeEmbSvc(),  # type: ignore[arg-type]
        cooldown_tracker=cooldown,
    )

    state = {"user": owner}
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_db] = lambda: _FakeMemberSession(members)
    app.dependency_overrides[get_current_user] = lambda: state["user"]
    app.dependency_overrides[get_ai_diagnostics_service] = lambda: diagnostics
    return (
        TestClient(app),
        state,
        ws.id,
        {
            "owner": owner,
            "editor": editor,
            "viewer": viewer,
            "outsider": outsider,
        },
    )


def test_ai_status_requires_auth_never_infers_neon_and_leaks_no_secrets() -> None:
    app = create_app()
    anon_client = TestClient(app)
    assert anon_client.get("/api/v1/ai/status").status_code in {401, 503}

    client, _state, _ws_id, _users = _build_env(configured=True)
    res = client.get("/api/v1/ai/status")
    assert res.status_code == 200
    body = res.json()
    assert body["configured"] is True
    assert body["default_model"] == "gemini-helium"
    assert body["complex_model"] == "gemini-4-neon"
    assert body["complex_model_status"] == "configured_unverified"
    assert body["complex_model_policy"] == "explicit_opt_in"
    assert body["embedding_dimensions"] == 1536
    assert body["store_default"] is False
    assert body["probe_rate_limit_scope"] == "per_process"
    assert "sk-test-secret-value" not in res.text


def test_ai_probe_rbac_mass_assignment_cooldown_and_independent_neon_failure() -> None:
    paid_err = GeminiServiceError(
        "gemini-4-neon requires a paid tier.",
        code="GEMINI_PAID_MODEL_REQUIRED",
        status_code=402,
        retryable=False,
    )
    client, state, ws_id, users = _build_env(configured=True, neon_error=paid_err)
    url = f"/api/v1/workspaces/{ws_id}/ai/probe"

    # EDITOR, VIEWER, and outsider are forbidden.
    for role_key in ("editor", "viewer", "outsider"):
        state["user"] = users[role_key]
        assert client.post(url, json={}).status_code == 403

    # OWNER extra fields rejected with 422.
    state["user"] = users["owner"]
    assert client.post(url, json={"unexpected": True}).status_code == 422

    # OWNER runs explicit probe: Helium + Embedding verified, Neon fails independently with 402.
    ok = client.post(url, json={"include_embedding": True, "include_complex_model": True})
    assert ok.status_code == 200
    payload = ok.json()
    assert payload["probe_rate_limit_scope"] == "per_process"
    by_target = {r["target"]: r for r in payload["results"]}
    assert by_target["default_generation"]["status"] == "verified"
    assert by_target["embedding"]["status"] == "verified"
    assert by_target["embedding"]["verified_dimensions"] == 1536
    assert by_target["complex_generation"]["status"] == "failed"
    assert by_target["complex_generation"]["error_code"] == "GEMINI_PAID_MODEL_REQUIRED"
    assert by_target["complex_generation"]["http_status"] == 402

    # Immediate repeat probe triggers per-process cooldown HTTP 429.
    repeat = client.post(url, json={})
    assert repeat.status_code == 429
    assert repeat.json()["code"] == "GEMINI_RATE_LIMITED"


def test_ai_probe_returns_503_when_unconfigured() -> None:
    client, _state, ws_id, _users = _build_env(configured=False)
    res = client.post(f"/api/v1/workspaces/{ws_id}/ai/probe", json={})
    assert res.status_code == 503
    assert res.json()["code"] == "GEMINI_UNCONFIGURED"


def test_per_process_probe_cooldown_prunes_expired_entries() -> None:
    cooldown = PerProcessProbeCooldown()
    ws_a = uuid.uuid4()
    ws_b = uuid.uuid4()
    user_a = uuid.uuid4()
    user_b = uuid.uuid4()

    cooldown.check_and_mark(
        workspace_id=ws_a, user_id=user_a, cooldown_seconds=30, now_monotonic=100.0
    )
    cooldown.check_and_mark(
        workspace_id=ws_b, user_id=user_b, cooldown_seconds=30, now_monotonic=120.0
    )
    assert len(cooldown._last_run) == 2

    # At t=135: (ws_a, user_a) is expired (35 >= 30), (ws_b, user_b) is still active (15 < 30).
    cooldown.check_and_mark(
        workspace_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        cooldown_seconds=30,
        now_monotonic=135.0,
    )
    assert (ws_a, user_a) not in cooldown._last_run
    assert (ws_b, user_b) in cooldown._last_run
    assert len(cooldown._last_run) == 2

    # Active entry remains enforced after pruning.
    try:
        cooldown.check_and_mark(
            workspace_id=ws_b, user_id=user_b, cooldown_seconds=30, now_monotonic=140.0
        )
    except GeminiServiceError as exc:
        assert exc.code == "GEMINI_RATE_LIMITED"
        assert exc.status_code == 429
    else:
        raise AssertionError("Expected active cooldown entry to raise GEMINI_RATE_LIMITED.")
