"""Tests verifying structured error envelopes, request IDs, and CORS enforcement."""

from __future__ import annotations

import secrets

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings, get_settings
from app.main import create_app


def test_unknown_route_returns_structured_404_with_request_id(client: TestClient) -> None:
    response = client.get("/api/v1/does-not-exist")
    assert response.status_code == 404
    body = response.json()
    assert body["code"] == "HTTP_404"
    assert "message" in body
    assert "detail" in body
    assert body["request_id"] == response.headers["X-Request-ID"]
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_valid_caller_request_id_is_echoed(client: TestClient) -> None:
    response = client.get("/api/v1/health/live", headers={"X-Request-ID": "nexora-test-123"})
    assert response.status_code == 200
    assert response.headers["X-Request-ID"] == "nexora-test-123"


@pytest.mark.parametrize("origin", ["http://localhost:5173", "http://localhost:3000"])
def test_cors_allows_configured_dev_origins(client: TestClient, origin: str) -> None:
    response = client.options(
        "/api/v1/health",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "GET",
        },
    )
    assert response.status_code == 200
    assert response.headers.get("access-control-allow-origin") == origin


def test_cors_allows_env_configured_production_origin() -> None:
    prod_origin = "https://nexora.example.com"
    prod_settings = Settings(
        _env_file=None,
        app_env="production",
        clerk_issuer="https://clerk.nexora.example.com",
        clerk_authorized_parties=prod_origin,
        cors_origins=f"{prod_origin}/",
        rate_limit_backend="postgres",
        rate_limit_hmac_secret=secrets.token_urlsafe(32),
    )
    app = create_app(settings_override=prod_settings)
    app.dependency_overrides[get_settings] = lambda: prod_settings

    with TestClient(app) as prod_client:
        response = prod_client.options(
            "/api/v1/health",
            headers={
                "Origin": prod_origin,
                "Access-Control-Request-Method": "GET",
            },
        )
        assert response.status_code == 200
        assert response.headers.get("access-control-allow-origin") == prod_origin


def test_cors_blocks_unlisted_origin(client: TestClient) -> None:
    response = client.options(
        "/api/v1/health",
        headers={
            "Origin": "https://evil.example.com",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert "access-control-allow-origin" not in response.headers
