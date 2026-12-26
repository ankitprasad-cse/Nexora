"""Tests verifying honest health, liveness, and readiness reporting."""

from __future__ import annotations

from fastapi.testclient import TestClient


def test_root_returns_service_metadata(client: TestClient) -> None:
    response = client.get("/")
    assert response.status_code == 200
    body = response.json()
    assert body["service"] == "Nexora API"
    assert body["health"] == "/api/v1/health"


def test_liveness_returns_ok(client: TestClient) -> None:
    response = client.get("/api/v1/health/live")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["service"] == "Nexora API"
    assert "timestamp" in body


def test_health_honestly_reports_unconfigured_database(client: TestClient) -> None:
    response = client.get("/api/v1/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "degraded"
    assert body["database"] == "unconfigured"
    assert body["environment"] == "test"


def test_readiness_returns_503_when_services_are_unconfigured(client: TestClient) -> None:
    response = client.get("/api/v1/health/ready")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "degraded"
    assert body["services"] == {
        "database": "unconfigured",
        "clerk_auth": "unconfigured",
        "cloudflare_r2": "unconfigured",
        "gemini_api": "unconfigured",
    }
