"""Shared pytest fixtures using isolated Settings with no external credentials."""

from __future__ import annotations

from collections.abc import Generator

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings, get_settings
from app.main import create_app


@pytest.fixture()
def unconfigured_settings() -> Settings:
    """Provide clean test settings mimicking a fresh setup before external keys are added."""
    return Settings(
        _env_file=None,
        app_env="test",
        cors_origins="http://localhost:3000,http://localhost:5173",
        database_url=None,
        database_url_direct=None,
        clerk_secret_key=None,
        r2_account_id=None,
        r2_access_key_id=None,
        r2_secret_access_key=None,
        r2_bucket_name=None,
        gemini_api_key=None,
    )


@pytest.fixture()
def client(unconfigured_settings: Settings) -> Generator[TestClient, None, None]:
    """FastAPI TestClient wired to isolated, unconfigured Settings."""
    app = create_app(settings_override=unconfigured_settings)
    app.dependency_overrides[get_settings] = lambda: unconfigured_settings
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
