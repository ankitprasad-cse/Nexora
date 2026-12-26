"""Phase 17 M5 tests: production startup guardrails, shutdown drain, and packaging checks."""

from __future__ import annotations

import asyncio
import re
import threading
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import app.db.session as session_module
import app.main as main_module
from app.core.config import Settings
from app.core.startup import validate_production_startup
from app.main import create_app, lifespan
from app.models.enums import ProcessingStatus
from app.repositories.tenant import ProcessingJobRepository
from app.services.ingestion_service import IngestionWorker, run_recovery_sweeper
from app.services.outbox_worker import run_outbox_sweeper

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PROD_SECRET = "prod-hmac-secret-material-value-with-32-plus-bytes!!"
_PROD_ISSUER = "https://clerk.nexora.example.com"
_PROD_ORIGIN = "https://app.nexora.example.com"
_PROD_PROXY_CIDR = "172.28.10.2/32"


def _make_prod_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "app_env": "production",
        "clerk_issuer": _PROD_ISSUER,
        "clerk_authorized_parties": _PROD_ORIGIN,
        "cors_origins": _PROD_ORIGIN,
        "rate_limit_backend": "postgres",
        "rate_limit_hmac_secret": _PROD_SECRET,
        "trusted_proxy_cidrs": _PROD_PROXY_CIDR,
        "ingestion_recovery_enabled": False,
        "r2_outbox_enabled": False,
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)


def test_production_startup_accepts_valid_https_config() -> None:
    settings = _make_prod_settings()
    validate_production_startup(settings)
    with TestClient(create_app(settings)) as client:
        response = client.get("/api/v1/health/live")
        assert response.status_code == 200


@pytest.mark.parametrize(
    ("overrides", "expected_fragment"),
    [
        ({"clerk_issuer": None}, "CLERK_ISSUER is required"),
        ({"clerk_issuer": ""}, "CLERK_ISSUER is required"),
        (
            {"clerk_issuer": "https://your-instance.clerk.accounts.dev"},
            "CLERK_ISSUER must be a real, non-placeholder",
        ),
        ({"clerk_issuer": "http://clerk.nexora.example.com"}, "CLERK_ISSUER must use https://"),
        ({"clerk_issuer": "https://localhost:8443"}, "CLERK_ISSUER must not use localhost"),
        ({"clerk_issuer": "https://127.0.0.1:8443"}, "CLERK_ISSUER must not use localhost"),
        ({"clerk_issuer": "https://[::1]:8443"}, "CLERK_ISSUER must not use localhost"),
        (
            {"clerk_issuer": "https://auth.localhost"},
            "CLERK_ISSUER must not use localhost",
        ),
        (
            {"clerk_issuer": "https://user:s3cr3t@clerk.nexora.example.com"},
            "CLERK_ISSUER must not embed credentials",
        ),
        ({"clerk_authorized_parties": ""}, "CLERK_AUTHORIZED_PARTIES must specify"),
        (
            {"clerk_authorized_parties": "http://app.nexora.example.com"},
            "CLERK_AUTHORIZED_PARTIES must use https://",
        ),
        (
            {"clerk_authorized_parties": "https://localhost:5173"},
            "CLERK_AUTHORIZED_PARTIES must not use localhost",
        ),
        (
            {"clerk_authorized_parties": f"{_PROD_ORIGIN},https://127.0.0.1:3000"},
            "CLERK_AUTHORIZED_PARTIES must not use localhost",
        ),
        (
            {"cors_origins": f"{_PROD_ORIGIN},http://localhost:5173"},
            "CORS_ORIGINS must use https://",
        ),
        (
            {"cors_origins": "https://localhost:5173"},
            "CORS_ORIGINS must not use localhost",
        ),
        (
            {"clerk_issuer": "https://REPLACE_WITH.clerk.accounts.dev"},
            "CLERK_ISSUER must be a real, non-placeholder",
        ),
        (
            {"clerk_issuer": "https://EXAMPLE.INVALID"},
            "CLERK_ISSUER must be a real, non-placeholder",
        ),
        ({"clerk_issuer": "https://0.0.0.0:8443"}, "CLERK_ISSUER must not use localhost"),
        ({"clerk_issuer": "https://[::]:8443"}, "CLERK_ISSUER must not use localhost"),
        (
            {"clerk_authorized_parties": "https://app.EXAMPLE.INVALID"},
            "CLERK_AUTHORIZED_PARTIES must contain real, non-placeholder",
        ),
        (
            {"cors_origins": "http://app.nexora.example.com"},
            "CORS_ORIGINS must use https://",
        ),
        (
            {"cors_origins": "https://REPLACE_WITH.example.com"},
            "CORS_ORIGINS must contain real, non-placeholder",
        ),
        (
            {"rate_limit_backend": "memory"},
            "RATE_LIMIT_BACKEND must be 'postgres' in production",
        ),
    ],
)
def test_production_startup_rejects_invalid_origins_without_leaking_secrets(
    overrides: dict[str, Any],
    expected_fragment: str,
) -> None:
    settings = _make_prod_settings(**overrides)
    with pytest.raises(RuntimeError) as exc_info:
        validate_production_startup(settings)
    message = str(exc_info.value)
    assert expected_fragment in message
    assert _PROD_SECRET not in message
    assert "s3cr3t" not in message


def test_cors_subpath_rejected_by_settings_and_startup_defense_in_depth() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="Invalid CORS origin"):
        _make_prod_settings(cors_origins="https://app.nexora.example.com/subpath")

    # Bypass Pydantic field validator to verify startup.py's defense-in-depth check directly.
    base = _make_prod_settings()
    bypassed = base.model_copy(update={"cors_origins": "https://app.nexora.example.com/subpath"})
    with pytest.raises(RuntimeError, match="CORS_ORIGINS must be an origin without a path"):
        validate_production_startup(bypassed)


def test_lifespan_fails_fast_in_production_before_launching_sweepers() -> None:
    settings = _make_prod_settings(
        clerk_issuer=None,
        ingestion_recovery_enabled=True,
        r2_outbox_enabled=True,
    )
    app = create_app(settings)
    with (
        patch.object(main_module, "run_recovery_sweeper") as mock_recovery,
        patch.object(main_module, "run_outbox_sweeper") as mock_outbox,
        pytest.raises(RuntimeError, match="CLERK_ISSUER is required"),
        TestClient(app),
    ):
        pass
    mock_recovery.assert_not_called()
    mock_outbox.assert_not_called()


@pytest.mark.parametrize("env_name", ["development", "staging", "test"])
def test_non_production_allows_localhost_http_and_omitted_issuer(env_name: str) -> None:
    kwargs: dict[str, Any] = {
        "app_env": env_name,
        "clerk_issuer": None,
        "clerk_authorized_parties": "http://localhost:5173,http://127.0.0.1:8080",
        "cors_origins": "http://localhost:5173,http://127.0.0.1:8080",
        "rate_limit_backend": "memory",
    }
    if env_name == "staging":
        kwargs["rate_limit_hmac_secret"] = _PROD_SECRET
    settings = Settings(_env_file=None, **kwargs)
    validate_production_startup(settings)


def test_lifespan_shutdown_drains_sweeper_and_disposes_engine() -> None:
    async def _run() -> None:
        settings = Settings(
            _env_file=None,
            app_env="development",
            ingestion_recovery_enabled=True,
            r2_outbox_enabled=False,
        )
        app = create_app(settings)
        observed: dict[str, bool] = {
            "stopped": False,
            "thread_stopped": False,
            "disposed": False,
        }

        async def _cooperative_sweeper(
            stop_event: asyncio.Event,
            _cfg: Settings,
            *,
            thread_stop_event: threading.Event | None = None,
        ) -> None:
            await stop_event.wait()
            observed["stopped"] = True
            observed["thread_stopped"] = (
                thread_stop_event is not None and thread_stop_event.is_set()
            )

        with (
            patch.object(main_module, "run_recovery_sweeper", side_effect=_cooperative_sweeper),
            patch.object(
                main_module,
                "dispose_engine_if_idle",
                side_effect=lambda **_kwargs: observed.__setitem__("disposed", True) or True,
            ),
        ):
            async with lifespan(app):
                await asyncio.sleep(0)

        assert observed["stopped"] is True
        assert observed["thread_stopped"] is True
        assert observed["disposed"] is True

    asyncio.run(_run())


def test_lifespan_shutdown_skips_engine_disposal_while_blocking_thread_is_active() -> None:
    """Real blocking thread test: cancelled task must NOT race dispose_engine_if_idle()."""
    entered = threading.Event()
    release = threading.Event()
    dispose_calls: list[str] = []

    class _FakeEngine:
        def dispose(self) -> None:
            dispose_calls.append("disposed")

    class _BlockingWorker:
        def sweep_once(self) -> int:
            entered.set()
            release.wait(timeout=5.0)
            return 0

    async def _run() -> None:
        settings = Settings(
            _env_file=None,
            app_env="development",
            ingestion_recovery_enabled=False,
            r2_outbox_enabled=True,
            r2_outbox_poll_interval_seconds=5,
        )
        app = create_app(settings)
        worker_fn = lambda: _BlockingWorker()  # noqa: E731

        async def _blocking_sweeper(
            stop_event: asyncio.Event,
            cfg: Settings,
            *,
            thread_stop_event: threading.Event | None = None,
        ) -> None:
            await run_outbox_sweeper(
                stop_event,
                cfg,
                worker_factory=worker_fn,  # type: ignore[arg-type]
                thread_stop_event=thread_stop_event,
            )

        with (
            patch.object(main_module, "_SHUTDOWN_TASK_TIMEOUT_SECONDS", 0.05),
            patch.object(main_module, "run_outbox_sweeper", side_effect=_blocking_sweeper),
            patch.object(session_module, "_engine", _FakeEngine()),
            patch.object(session_module, "_session_factory", object()),
            patch.object(session_module, "_shutting_down", False),
        ):
            try:
                async with lifespan(app):
                    assert await asyncio.to_thread(entered.wait, 2.0)

                # While the blocking thread is still running, disposal MUST be deferred
                # and shutdown state must prevent engine recreation.
                assert session_module.active_background_db_workers() == 1
                assert dispose_calls == []
                assert session_module.dispose_engine_if_idle() is False
                assert dispose_calls == []
                assert session_module._shutting_down is True
                assert session_module.get_session_factory() is None
            finally:
                release.set()
                deadline = asyncio.get_running_loop().time() + 2.0
                while session_module.active_background_db_workers() > 0:
                    if asyncio.get_running_loop().time() >= deadline:
                        break
                    await asyncio.sleep(0.01)

            assert session_module.active_background_db_workers() == 0
            assert session_module.dispose_engine_if_idle() is True
            assert dispose_calls == ["disposed"]

    asyncio.run(_run())


def test_lifespan_shutdown_disposes_engine_when_sweeper_raises() -> None:
    async def _run() -> None:
        settings = Settings(
            _env_file=None,
            app_env="development",
            ingestion_recovery_enabled=True,
            r2_outbox_enabled=False,
        )
        app = create_app(settings)

        created_tasks: list[asyncio.Task[Any]] = []
        real_create_task = asyncio.create_task

        def _capture_task(coro: Any) -> asyncio.Task[Any]:
            task = real_create_task(coro)
            created_tasks.append(task)
            return task

        async def _failing_sweeper(
            _stop_event: asyncio.Event,
            _cfg: Settings,
            *,
            thread_stop_event: threading.Event | None = None,
        ) -> None:
            _ = thread_stop_event
            raise ValueError("simulated sweeper failure")

        with (
            patch.object(main_module.asyncio, "create_task", side_effect=_capture_task),
            patch.object(main_module, "run_recovery_sweeper", side_effect=_failing_sweeper),
            patch.object(main_module, "dispose_engine_if_idle", return_value=True) as mock_dispose,
        ):
            async with lifespan(app):
                await asyncio.sleep(0)

        assert len(created_tasks) == 1
        exc = created_tasks[0].exception()
        assert isinstance(exc, ValueError)
        assert str(exc) == "simulated sweeper failure"
        mock_dispose.assert_called_once_with(shutting_down=True)

    asyncio.run(_run())


def _read(rel_path: str) -> str:
    return (_REPO_ROOT / rel_path).read_text(encoding="utf-8")


def _extract_top_level_block(compose_text: str, section_header: str) -> str:
    pattern = rf"(?m)^{re.escape(section_header)}\n((?:  .*\n|\n|#.*\n)*)"
    match = re.search(pattern, compose_text)
    assert match is not None, f"Missing section '{section_header}' in docker-compose.yml"
    return match.group(1)


def _extract_service_block(compose_text: str, service_name: str) -> str:
    pattern = rf"(?m)^  {re.escape(service_name)}:\n((?:    .*\n|\n)*)"
    match = re.search(pattern, compose_text)
    assert match is not None, f"Missing service block '{service_name}' in docker-compose.yml"
    return match.group(1)


def _extract_nginx_location_block(conf_text: str, location_header: str) -> str:
    pattern = rf"(?m)^\s*{re.escape(location_header)}\s*\{{"
    match = re.search(pattern, conf_text)
    assert match is not None, f"Missing Nginx block '{location_header}'"
    depth = 1
    idx = match.end()
    while idx < len(conf_text) and depth > 0:
        if conf_text[idx] == "{":
            depth += 1
        elif conf_text[idx] == "}":
            depth -= 1
        idx += 1
    assert depth == 0, f"Unclosed Nginx block '{location_header}'"
    return conf_text[match.end() : idx - 1]


def test_compose_network_isolation_and_shutdown_budget() -> None:
    compose = _read("docker-compose.yml")
    backend_common = _extract_top_level_block(compose, "x-backend-common: &backend-common")
    assert "backend-1:" in compose
    assert "backend-2:" in compose
    assert 'TRUSTED_PROXY_CIDRS: "172.28.10.2/32"' in backend_common
    assert 'UVICORN_WORKERS: "1"' in backend_common
    assert "DATABASE_URL: ${DATABASE_URL:-}" not in backend_common
    assert "RATE_LIMIT_HMAC_SECRET: ${RATE_LIMIT_HMAC_SECRET:-}" not in backend_common
    assert "/tmp:size=128m,nosuid,noexec" in backend_common
    assert "dispose_engine_if_idle" in compose
    assert "Shell-exported variables are NOT automatically" in compose
    assert "0.0.0.0/0" not in compose
    assert "ipv4_address: 172.28.10.2" in compose
    assert '"127.0.0.1:8080:8080"' in compose
    assert "pgvector/pgvector:pg16" in compose
    assert 'profiles: ["local-db"]' in compose
    assert "VERIFY-DIGEST-BEFORE-MERGE" not in compose
    assert (
        "nginxinc/nginx-unprivileged:1.27-alpine"
        "@sha256:65e3e85dbaed8ba248841d9d58a899b6197106c23cb0ff1a132b7bfe0547e4c0"
    ) in compose
    assert (
        "pgvector/pgvector:pg16"
        "@sha256:e6d8e5e37ceb25639628e11ca011b90ff6f2b7beb9c2698b2575f3b0038a4c30"
    ) in compose

    frontend_block = _extract_service_block(compose, "frontend")
    assert "/tmp:size=32m,nosuid,noexec" in frontend_block
    assert "/var/cache/nginx:size=32m,nosuid,noexec" in frontend_block
    assert "/var/run:size=8m,nosuid,noexec" in frontend_block

    proxy_block = _extract_service_block(compose, "reverse-proxy")
    assert "/tmp:size=64m,nosuid,noexec" in proxy_block
    assert "/var/cache/nginx:size=32m,nosuid,noexec" in proxy_block
    assert "/var/run:size=8m,nosuid,noexec" in proxy_block

    local_db_block = _extract_service_block(compose, "local-db")
    assert "no-new-privileges:true" in local_db_block

    grace_match = re.search(r"stop_grace_period:\s*(\d+)s", backend_common)
    uvicorn_match = re.search(r'UVICORN_GRACEFUL_SHUTDOWN_SECONDS:\s*"(\d+)"', backend_common)
    assert grace_match is not None and uvicorn_match is not None
    stop_grace = int(grace_match.group(1))
    uvicorn_grace = int(uvicorn_match.group(1))
    assert stop_grace > uvicorn_grace + int(main_module._SHUTDOWN_TASK_TIMEOUT_SECONDS)

    for private_service in ("backend-1", "backend-2", "frontend", "local-db"):
        block = _extract_service_block(compose, private_service)
        assert re.search(r"(?m)^\s+ports:", block) is None, (
            f"Service '{private_service}' must not publish host ports"
        )


def test_nginx_dynamic_upstream_and_spa_security_headers() -> None:
    proxy_conf = _read("deploy/nginx/reverse-proxy.conf")
    assert "resolver 127.0.0.11 valid=10s ipv6=off;" in proxy_conf
    assert "zone backend_pool 64k;" in proxy_conf
    assert "server backend-1:8000" in proxy_conf
    assert "server backend-2:8000" in proxy_conf
    assert " resolve;" in proxy_conf
    assert "proxy_set_header Host $http_host;" in proxy_conf
    assert "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;" in proxy_conf

    exact_health_block = _extract_nginx_location_block(proxy_conf, "location = /api/v1/health")
    assert "proxy_next_upstream off;" in exact_health_block

    sub_health_block = _extract_nginx_location_block(proxy_conf, "location /api/v1/health/")
    assert "proxy_next_upstream off;" in sub_health_block

    api_block = _extract_nginx_location_block(proxy_conf, "location /api/")
    api_retry_match = re.search(r"proxy_next_upstream\s+([^;]+);", api_block)
    assert api_retry_match is not None
    api_retry_value = api_retry_match.group(1).strip()
    assert api_retry_value == "error timeout invalid_header http_502 http_504"
    assert "http_503" not in api_retry_value
    assert "off" not in api_retry_value.split()

    spa_conf = _read("deploy/nginx/frontend.conf")
    assert "listen 8080;" in spa_conf
    assert "location = /healthz" in spa_conf
    assert "try_files $uri $uri/ /index.html;" in spa_conf
    assert "no-cache, must-revalidate" in spa_conf
    assert "immutable" in spa_conf
    assert "https://fonts.googleapis.com" in spa_conf
    assert "https://fonts.gstatic.com" in spa_conf
    assert 'X-Content-Type-Options "nosniff"' in spa_conf
    assert 'X-Frame-Options "DENY"' in spa_conf
    assert 'Referrer-Policy "strict-origin-when-cross-origin"' in spa_conf


def test_dockerfiles_ci_workflows_and_runbooks_follow_m5_security_rules() -> None:
    backend_df = _read("backend/Dockerfile")
    assert "USER 10001:10001" in backend_df
    assert "UVICORN_GRACEFUL_SHUTDOWN_SECONDS=15" in backend_df
    assert "/api/v1/health/live" in backend_df
    assert "exec uvicorn app.main:app" in backend_df
    assert "COPY .env" not in backend_df
    assert "VERIFY-DIGEST-BEFORE-MERGE" not in backend_df
    pinned_python = (
        "FROM python:3.12-slim"
        "@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76"
    )
    assert backend_df.count(pinned_python) == 2

    frontend_df = _read("Dockerfile.frontend")
    assert "bun install --frozen-lockfile" in frontend_df
    assert "bun run build" in frontend_df
    assert "nginxinc/nginx-unprivileged" in frontend_df
    assert "USER 101" in frontend_df
    assert "/healthz" in frontend_df
    assert "VERIFY-DIGEST-BEFORE-MERGE" not in frontend_df
    assert (
        "FROM oven/bun:1.4.5-alpine"
        "@sha256:da816670775f4c2b4e990b6b1847cf5540dcdc721a42033dd331ce7a88ba6a3b"
    ) in frontend_df
    assert (
        "FROM node:22-alpine"
        "@sha256:83d923b3c7447fd998cbada9d918d67f64efc7375a104f4ce681f0e8cd496400"
    ) in frontend_df
    assert (
        "FROM nginxinc/nginx-unprivileged:1.27-alpine"
        "@sha256:65e3e85dbaed8ba248841d9d58a899b6197106c23cb0ff1a132b7bfe0547e4c0"
    ) in frontend_df
    for forbidden_secret in (
        "CLERK_SECRET",
        "GEMINI_API_KEY",
        "DATABASE_URL",
        "RATE_LIMIT_HMAC_SECRET",
        "R2_SECRET",
    ):
        assert forbidden_secret not in frontend_df

    backend_ci = _read(".github/workflows/backend-ci.yml")
    assert "permissions:\n  contents: read" in backend_ci
    assert "docker-compose.yml" in backend_ci
    assert "deploy/nginx/**" in backend_ci
    assert "Dockerfile.frontend" in backend_ci
    for trigger in ("push", "pull_request"):
        trigger_match = re.search(
            rf"(?m)^  {trigger}:\n((?:    .*\n|\n)*)",
            backend_ci,
        )
        assert trigger_match is not None, f"Missing '{trigger}:' block in backend-ci.yml"
        paths_match = re.search(
            r"(?m)^    paths:\n((?:      .*\n)*)",
            trigger_match.group(1),
        )
        assert paths_match is not None, f"Missing '{trigger}.paths:' block in backend-ci.yml"
        assert '".github/workflows/frontend-ci.yml"' in paths_match.group(1)
    runtime_reqs = _read("backend/requirements.txt")
    dev_reqs = _read("backend/requirements-dev.txt")
    assert "pytest" not in runtime_reqs
    assert "ruff" not in runtime_reqs
    assert "-r requirements.txt" in dev_reqs
    assert "pytest>=9.0.3,<10.0.0" in dev_reqs
    assert "pytest-asyncio>=1.5.0,<2.0.0" in dev_reqs
    assert "ruff>=0.8.0,<1.0.0" in dev_reqs
    assert "requirements-dev.txt" not in _read("backend/Dockerfile")
    assert "pip install -r requirements-dev.txt" in backend_ci
    assert "pip install pip-audit" in backend_ci
    assert "pip install ruff pytest" not in backend_ci
    assert "pip-audit -r requirements.txt --strict --ignore-vuln CVE-2026-137940" in backend_ci
    assert "push: false" in backend_ci
    assert "push: true" not in backend_ci
    assert "VERIFY-SHA-BEFORE-MERGE" not in backend_ci
    pinned_action_re = re.compile(
        r"^\s+uses:\s+[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}\s+#\s+v\d+\.\d+\.\d+$"
    )
    backend_uses = [ln for ln in backend_ci.splitlines() if re.match(r"^\s+uses:", ln)]
    assert len(backend_uses) == 5
    assert all(pinned_action_re.match(ln) for ln in backend_uses)

    frontend_ci = _read(".github/workflows/frontend-ci.yml")
    assert "permissions:\n  contents: read" in frontend_ci
    assert 'bun-version: "1.4.5"' in frontend_ci
    assert "bun install --frozen-lockfile" in frontend_ci
    assert "bun audit --audit-level=high" in frontend_ci
    assert "push: false" in frontend_ci
    assert "push: true" not in frontend_ci
    assert "VERIFY-SHA-BEFORE-MERGE" not in frontend_ci
    frontend_uses = [ln for ln in frontend_ci.splitlines() if re.match(r"^\s+uses:", ln)]
    assert len(frontend_uses) == 6
    assert all(pinned_action_re.match(ln) for ln in frontend_uses)

    deploy_runbook = _read("docs/DEPLOYMENT_RUNBOOK.md")
    assert "dispose_engine_if_idle" in deploy_runbook
    assert "dispose_engine()" not in deploy_runbook

    ops_runbook = _read("docs/ROLLBACK_AND_OPERATIONS_RUNBOOK.md")
    assert "leasing" in ops_runbook
    assert "RATE_LIMIT_HMAC_SECRET_PREVIOUS" in ops_runbook
    assert "RATE_LIMIT_HMAC_PREVIOUS_EXPIRES_AT" in ops_runbook
    assert "max_rate_limit_window_seconds" in ops_runbook

    assert Settings(_env_file=None).rag_min_similarity_score == 0.35


# ---------------------------------------------------------------------------
# Phase 17 M5 second-review remediation regression tests
# ---------------------------------------------------------------------------


class _FakeJobRecord:
    def __init__(
        self,
        *,
        job_id: uuid.UUID,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
        attempt_count: int = 0,
        max_attempts: int = 4,
        status: ProcessingStatus = ProcessingStatus.PENDING,
        lease_generation: int = 0,
    ) -> None:
        self.id = job_id
        self.workspace_id = workspace_id
        self.document_id = document_id
        self.attempt_count = attempt_count
        self.max_attempts = max_attempts
        self.status = status
        self.lease_owner: str | None = None
        self.lease_token: uuid.UUID | None = None
        self.lease_generation = lease_generation
        self.lease_expires_at: datetime | None = None
        self.next_retry_at: datetime | None = None
        self.started_at: datetime | None = None
        self.completed_at: datetime | None = None
        self.last_error: str | None = None
        self.source_sha256: str | None = "a" * 64


class _FakeDocRecord:
    def __init__(
        self,
        *,
        doc_id: uuid.UUID,
        workspace_id: uuid.UUID,
        processing_status: ProcessingStatus = ProcessingStatus.PENDING,
    ) -> None:
        self.id = doc_id
        self.workspace_id = workspace_id
        self.processing_status = processing_status


class _FakeScalarResult:
    def __init__(self, row: Any) -> None:
        self._row = row

    def scalar_one_or_none(self) -> Any:
        return self._row


class _FakeReleaseSession:
    """Minimal session double simulating fenced SELECT ... FOR UPDATE behavior."""

    def __init__(
        self,
        jobs: dict[uuid.UUID, _FakeJobRecord],
        docs: dict[uuid.UUID, _FakeDocRecord],
        *,
        lock_match_override: dict[uuid.UUID, bool] | None = None,
    ) -> None:
        self._jobs = jobs
        self._docs = docs
        self._lock_match_override = lock_match_override or {}
        self.committed = False
        self.rolled_back = False
        self.closed = False

    def execute(self, stmt: Any) -> _FakeScalarResult:
        # Compile SQLAlchemy 2.0 Select to verify SQL clauses and bound parameters.
        compiled = stmt.compile()
        sql_upper = str(compiled).upper()
        assert "LEASE_EXPIRES_AT IS NOT NULL" in sql_upper
        assert "FOR UPDATE" in sql_upper
        params = compiled.params
        job_id = params.get("id_1")
        job = self._jobs.get(job_id) if job_id is not None else None
        if job is None:
            return _FakeScalarResult(None)
        if not self._lock_match_override.get(job.id, True):
            return _FakeScalarResult(None)
        if (
            job.workspace_id != params.get("workspace_id_1")
            or job.document_id != params.get("document_id_1")
            or job.lease_token != params.get("lease_token_1")
            or job.lease_generation != params.get("lease_generation_1")
            or job.status != params.get("status_1")
            or job.lease_expires_at is None
            or job.lease_expires_at <= params.get("lease_expires_at_1")
        ):
            return _FakeScalarResult(None)
        return _FakeScalarResult(job)

    def flush(self) -> None:
        pass

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True

    def close(self) -> None:
        self.closed = True


def _make_fake_batch(
    attempt_counts: list[int],
    *,
    max_attempts: int = 4,
) -> tuple[dict[uuid.UUID, _FakeJobRecord], dict[uuid.UUID, _FakeDocRecord]]:
    ws_id = uuid.uuid4()
    jobs: dict[uuid.UUID, _FakeJobRecord] = {}
    docs: dict[uuid.UUID, _FakeDocRecord] = {}
    for attempts in attempt_counts:
        job_id = uuid.uuid4()
        doc_id = uuid.uuid4()
        jobs[job_id] = _FakeJobRecord(
            job_id=job_id,
            workspace_id=ws_id,
            document_id=doc_id,
            attempt_count=attempts,
            max_attempts=max_attempts,
        )
        docs[doc_id] = _FakeDocRecord(doc_id=doc_id, workspace_id=ws_id)
    return jobs, docs


@pytest.mark.parametrize("stop_after_index", [0, 1, 2])
def test_ingestion_sweep_releases_unexecuted_claims_without_burning_attempts(
    stop_after_index: int,
) -> None:
    """Shutdown at any batch position must release skipped claims in canonical lock order."""
    jobs, docs = _make_fake_batch([0, 3, 1], max_attempts=4)
    job_list = list(jobs.values())
    executed_ids: list[uuid.UUID] = []
    created_sessions: list[_FakeReleaseSession] = []
    lock_events: list[tuple[str, uuid.UUID]] = []
    stop_flag = {"stop": False}

    class _FakeWorkspaceRepo:
        def __init__(self, _session: Any) -> None:
            pass

        def get_by_id_for_update(self, workspace_id: uuid.UUID) -> object:
            lock_events.append(("workspace", workspace_id))
            return object()

    class _FakeClaimRepo:
        def __init__(self, session: Any) -> None:
            self._session = session

        def claim_eligible_jobs(
            self,
            *,
            now: datetime,
            lease_owner: str,
            lease_seconds: int,
            batch_size: int,
        ) -> tuple[list[_FakeJobRecord], list[_FakeJobRecord]]:
            _ = batch_size
            for job in job_list:
                job.attempt_count += 1
                job.lease_generation += 1
                job.lease_token = uuid.uuid4()
                job.lease_owner = lease_owner
                job.lease_expires_at = now + timedelta(seconds=lease_seconds)
                job.status = ProcessingStatus.EXTRACTING
            if stop_after_index == 0:
                stop_flag["stop"] = True
            return list(job_list), []

        def release_unexecuted_claim_fenced(
            self,
            *,
            job_id: uuid.UUID,
            workspace_id: uuid.UUID,
            document_id: uuid.UUID,
            lease_token: uuid.UUID,
            lease_generation: int,
            now: datetime,
        ) -> _FakeJobRecord | None:
            lock_events.append(("job", job_id))
            return ProcessingJobRepository(self._session).release_unexecuted_claim_fenced(
                job_id=job_id,
                workspace_id=workspace_id,
                document_id=document_id,
                lease_token=lease_token,
                lease_generation=lease_generation,
                now=now,
            )

    class _FakeDocRepo:
        def __init__(self, _session: Any) -> None:
            pass

        def get_in_workspace(
            self, *, entity_id: uuid.UUID, workspace_id: uuid.UUID
        ) -> _FakeDocRecord | None:
            doc = docs.get(entity_id)
            return doc if doc is not None and doc.workspace_id == workspace_id else None

        def get_by_id_for_update(
            self, *, document_id: uuid.UUID, workspace_id: uuid.UUID
        ) -> _FakeDocRecord | None:
            lock_events.append(("document", document_id))
            return self.get_in_workspace(entity_id=document_id, workspace_id=workspace_id)

    def _session_factory() -> _FakeReleaseSession:
        session = _FakeReleaseSession(jobs, docs)
        created_sessions.append(session)
        return session

    def _fake_execute(claim: Any) -> str:
        executed_ids.append(claim.job_id)
        job = jobs[claim.job_id]
        job.status = ProcessingStatus.INDEXED
        docs[claim.document_id].processing_status = ProcessingStatus.INDEXED
        if len(executed_ids) == stop_after_index:
            stop_flag["stop"] = True
        return "indexed"

    settings = Settings(_env_file=None, app_env="test")
    worker = IngestionWorker(
        session_factory=_session_factory,  # type: ignore[arg-type]
        settings=settings,
    )
    with (
        patch("app.services.ingestion_service.WorkspaceRepository", _FakeWorkspaceRepo),
        patch("app.services.ingestion_service.ProcessingJobRepository", _FakeClaimRepo),
        patch("app.services.ingestion_service.DocumentRepository", _FakeDocRepo),
        patch.object(worker, "_execute_claimed_job", side_effect=_fake_execute),
    ):
        processed = worker.sweep_once(
            owner_id="worker-a",
            should_stop=lambda: stop_flag["stop"],
        )

    assert processed == stop_after_index
    expected_released = len(job_list) - stop_after_index
    assert len(created_sessions) == 1 + expected_released
    assert created_sessions[0].committed is True
    assert created_sessions[0].closed is True
    for rel_session in created_sessions[1:]:
        assert rel_session.committed is True
        assert rel_session.rolled_back is False
        assert rel_session.closed is True

    # Verify canonical workspace -> document -> job lock order for every released claim.
    lock_kinds = [kind for kind, _ in lock_events]
    assert lock_kinds == ["workspace", "document", "job"] * expected_released

    expected_attempts = [0, 3, 1]
    for idx, job in enumerate(job_list):
        doc = docs[job.document_id]
        if idx < stop_after_index:
            assert job.status == ProcessingStatus.INDEXED
            assert doc.processing_status == ProcessingStatus.INDEXED
            assert job.attempt_count == expected_attempts[idx] + 1
        else:
            # Skipped job (including final-attempt job idx=1 at attempt 3/4) is safely released.
            assert job.status == ProcessingStatus.PENDING
            assert doc.processing_status == ProcessingStatus.PENDING
            assert job.attempt_count == expected_attempts[idx]
            assert job.lease_owner is None
            assert job.lease_token is None
            assert job.lease_expires_at is None
            assert job.next_retry_at is None
            assert job.lease_generation == 1  # Monotonic fence preserved.


def test_ingestion_sweep_rolls_back_when_release_fence_rejected() -> None:
    """When a skipped claim's lease is lost before release, session must roll back."""
    jobs, docs = _make_fake_batch([1], max_attempts=4)
    job = next(iter(jobs.values()))
    doc = docs[job.document_id]
    created_sessions: list[_FakeReleaseSession] = []
    stop_flag = {"stop": False}

    class _FakeWorkspaceRepo:
        def __init__(self, _session: Any) -> None:
            pass

        def get_by_id_for_update(self, _workspace_id: uuid.UUID) -> object:
            return object()

    class _FakeClaimRepo:
        def __init__(self, session: Any) -> None:
            self._session = session

        def claim_eligible_jobs(
            self,
            *,
            now: datetime,
            lease_owner: str,
            lease_seconds: int,
            batch_size: int,
        ) -> tuple[list[_FakeJobRecord], list[_FakeJobRecord]]:
            _ = batch_size
            job.attempt_count += 1
            job.lease_generation += 1
            job.lease_token = uuid.uuid4()
            job.lease_owner = lease_owner
            job.lease_expires_at = now + timedelta(seconds=lease_seconds)
            job.status = ProcessingStatus.EXTRACTING
            stop_flag["stop"] = True
            return [job], []

        def release_unexecuted_claim_fenced(
            self,
            *,
            job_id: uuid.UUID,
            workspace_id: uuid.UUID,
            document_id: uuid.UUID,
            lease_token: uuid.UUID,
            lease_generation: int,
            now: datetime,
        ) -> _FakeJobRecord | None:
            # Simulate another worker stealing the lease before release executes.
            job.lease_generation += 1
            job.lease_token = uuid.uuid4()
            job.lease_owner = "worker-stealer"
            return ProcessingJobRepository(self._session).release_unexecuted_claim_fenced(
                job_id=job_id,
                workspace_id=workspace_id,
                document_id=document_id,
                lease_token=lease_token,
                lease_generation=lease_generation,
                now=now,
            )

    class _FakeDocRepo:
        def __init__(self, _session: Any) -> None:
            pass

        def get_in_workspace(
            self, *, entity_id: uuid.UUID, workspace_id: uuid.UUID
        ) -> _FakeDocRecord | None:
            found = docs.get(entity_id)
            return found if found is not None and found.workspace_id == workspace_id else None

        def get_by_id_for_update(
            self, *, document_id: uuid.UUID, workspace_id: uuid.UUID
        ) -> _FakeDocRecord | None:
            return self.get_in_workspace(entity_id=document_id, workspace_id=workspace_id)

    def _session_factory() -> _FakeReleaseSession:
        session = _FakeReleaseSession(jobs, docs)
        created_sessions.append(session)
        return session

    settings = Settings(_env_file=None, app_env="test")
    worker = IngestionWorker(
        session_factory=_session_factory,  # type: ignore[arg-type]
        settings=settings,
    )
    with (
        patch("app.services.ingestion_service.WorkspaceRepository", _FakeWorkspaceRepo),
        patch("app.services.ingestion_service.ProcessingJobRepository", _FakeClaimRepo),
        patch("app.services.ingestion_service.DocumentRepository", _FakeDocRepo),
    ):
        processed = worker.sweep_once(
            owner_id="worker-a",
            should_stop=lambda: stop_flag["stop"],
        )

    assert processed == 0
    assert len(created_sessions) == 2
    assert created_sessions[1].committed is False
    assert created_sessions[1].rolled_back is True
    assert created_sessions[1].closed is True
    assert job.lease_owner == "worker-stealer"
    assert job.attempt_count == 2
    assert doc.processing_status == ProcessingStatus.EXTRACTING


def test_release_unexecuted_claim_fenced_rejects_stale_or_expired_lease() -> None:
    now = datetime.now(UTC)
    jobs, docs = _make_fake_batch([3], max_attempts=4)
    job = next(iter(jobs.values()))
    token = uuid.uuid4()
    job.status = ProcessingStatus.EXTRACTING
    job.attempt_count = 4
    job.lease_generation = 2
    job.lease_token = token
    job.lease_owner = "worker-b"
    job.lease_expires_at = now + timedelta(seconds=60)

    repo = ProcessingJobRepository(_FakeReleaseSession(jobs, docs))  # type: ignore[arg-type]

    # Wrong token (stale worker).
    assert (
        repo.release_unexecuted_claim_fenced(
            job_id=job.id,
            workspace_id=job.workspace_id,
            document_id=job.document_id,
            lease_token=uuid.uuid4(),
            lease_generation=2,
            now=now,
        )
        is None
    )
    # Wrong generation.
    assert (
        repo.release_unexecuted_claim_fenced(
            job_id=job.id,
            workspace_id=job.workspace_id,
            document_id=job.document_id,
            lease_token=token,
            lease_generation=1,
            now=now,
        )
        is None
    )
    # Expired lease.
    assert (
        repo.release_unexecuted_claim_fenced(
            job_id=job.id,
            workspace_id=job.workspace_id,
            document_id=job.document_id,
            lease_token=token,
            lease_generation=2,
            now=now + timedelta(seconds=120),
        )
        is None
    )
    # Already transitioned past EXTRACTING (actively running).
    job.status = ProcessingStatus.EMBEDDING
    assert (
        repo.release_unexecuted_claim_fenced(
            job_id=job.id,
            workspace_id=job.workspace_id,
            document_id=job.document_id,
            lease_token=token,
            lease_generation=2,
            now=now,
        )
        is None
    )
    assert job.attempt_count == 4
    assert job.lease_owner == "worker-b"
    assert job.lease_token == token

    # Matching active EXTRACTING claim succeeds and rolls back attempt_count.
    job.status = ProcessingStatus.EXTRACTING
    released = repo.release_unexecuted_claim_fenced(
        job_id=job.id,
        workspace_id=job.workspace_id,
        document_id=job.document_id,
        lease_token=token,
        lease_generation=2,
        now=now,
    )
    assert released is job
    assert job.status == ProcessingStatus.PENDING
    assert job.attempt_count == 3
    assert job.lease_generation == 2
    assert job.lease_owner is None
    assert job.lease_token is None
    assert job.lease_expires_at is None
    assert job.next_retry_at is None


def test_engine_initialization_locked_against_concurrent_creation_and_shutdown() -> None:
    created_engines: list[object] = []
    barrier = threading.Barrier(6)
    results: list[object] = []
    factories: list[object] = []
    lock = threading.Lock()

    class _FakeEngine:
        def __init__(self) -> None:
            self.disposed = False

        def dispose(self) -> None:
            self.disposed = True

    def _fake_create_engine(*_args: Any, **_kwargs: Any) -> _FakeEngine:
        engine = _FakeEngine()
        created_engines.append(engine)
        return engine

    def _fake_sessionmaker(*, bind: Any, **_kwargs: Any) -> tuple[str, Any]:
        return ("factory", bind)

    settings = Settings(
        _env_file=None,
        app_env="test",
        database_url="postgresql+psycopg://user:pass@localhost:5432/nexora",
    )

    def _worker(idx: int) -> None:
        barrier.wait(timeout=2.0)
        if idx % 2 == 0:
            eng = session_module.get_engine(settings)
            with lock:
                results.append(eng)
        else:
            fac = session_module.get_session_factory(settings)
            with lock:
                factories.append(fac)

    with (
        patch.object(session_module, "_engine", None),
        patch.object(session_module, "_session_factory", None),
        patch.object(session_module, "_shutting_down", False),
        patch.object(session_module, "create_engine", side_effect=_fake_create_engine),
        patch.object(session_module, "sessionmaker", side_effect=_fake_sessionmaker),
    ):
        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=2.0)

        assert len(created_engines) == 1
        assert all(eng is created_engines[0] for eng in results)
        assert all(fac == ("factory", created_engines[0]) for fac in factories)

        assert session_module.dispose_engine_if_idle(shutting_down=True) is True
        assert created_engines[0].disposed is True  # type: ignore[attr-defined]
        # Shutdown latch prevents engine recreation.
        assert session_module.get_engine(settings) is None
        assert session_module.get_session_factory(settings) is None
        assert len(created_engines) == 1

        # Reset allows normal startup again.
        session_module.reset_engine_shutdown_state()
        assert session_module.get_engine(settings) is not None
        assert len(created_engines) == 2


@pytest.mark.parametrize("exc_factory", [lambda: SystemExit(42), lambda: KeyboardInterrupt()])
def test_tracked_daemon_thread_wraps_non_exception_base_exception(
    exc_factory: Any,
) -> None:
    async def _run() -> None:
        def _boom() -> None:
            raise exc_factory()

        with pytest.raises(RuntimeError, match="aborted with"):
            await session_module.run_in_tracked_daemon_thread(
                _boom,
                thread_name="nexora-test-base-exc",
            )
        assert session_module.active_background_db_workers() == 0

    asyncio.run(_run())


def test_outbox_and_recovery_sweepers_use_threading_event_and_duck_typed_should_stop() -> None:
    observed: dict[str, Any] = {"outbox_should_stop": None, "recovery_should_stop": None}
    outbox_entered = threading.Event()
    recovery_entered = threading.Event()
    async_stop = asyncio.Event()
    thread_stop = threading.Event()

    class _DuckWorker:
        def sweep_once(self, *, should_stop: Any = None) -> int:
            observed["outbox_should_stop"] = should_stop
            outbox_entered.set()
            return 0

    class _FakeRecoveryWorker:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def sweep_once(self, *, should_stop: Any = None) -> int:
            observed["recovery_should_stop"] = should_stop
            recovery_entered.set()
            return 0

    async def _run() -> None:
        settings = Settings(
            _env_file=None,
            app_env="development",
            r2_outbox_enabled=True,
            r2_outbox_poll_interval_seconds=5,
            ingestion_recovery_enabled=True,
            ingestion_recovery_interval_seconds=5,
        )
        outbox_task = asyncio.create_task(
            run_outbox_sweeper(
                async_stop,
                settings,
                worker_factory=lambda: _DuckWorker(),  # type: ignore[arg-type]
                thread_stop_event=thread_stop,
            )
        )
        try:
            assert await asyncio.to_thread(outbox_entered.wait, 2.0)
            assert callable(observed["outbox_should_stop"])
            assert observed["outbox_should_stop"]() is False
        finally:
            thread_stop.set()
            async_stop.set()
            await asyncio.wait_for(outbox_task, timeout=2.0)
        assert observed["outbox_should_stop"]() is True

        # Recovery sweeper mirrors asyncio.Event into threading.Event when none passed.
        async_stop2 = asyncio.Event()
        with (
            patch("app.services.ingestion_service.get_session_factory", return_value=object()),
            patch("app.services.ingestion_service.IngestionWorker", _FakeRecoveryWorker),
        ):
            recovery_task = asyncio.create_task(run_recovery_sweeper(async_stop2, settings))
            try:
                assert await asyncio.to_thread(recovery_entered.wait, 2.0)
                assert callable(observed["recovery_should_stop"])
                assert observed["recovery_should_stop"]() is False
            finally:
                async_stop2.set()
                await asyncio.wait_for(recovery_task, timeout=2.0)
            assert observed["recovery_should_stop"]() is True

    asyncio.run(_run())
