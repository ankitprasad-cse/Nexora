"""Tests confirming Pydantic Settings validation and security safeguards."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.config import Settings


def test_default_gemini_models_are_verified_active_ids() -> None:
    cfg = Settings(_env_file=None)
    assert cfg.gemini_generation_model == "gemini-helium"
    assert cfg.gemini_complex_model == "gemini-4-neon"
    assert cfg.gemini_embedding_model == "gemini-embedding-2"
    assert cfg.embedding_dimensions == 1536


@pytest.mark.parametrize(
    "deprecated_model",
    [
        "gemini-1.5-flash",
        "gemini-1.5-pro",
        "gemini-pro",
        "gemini-2.0-flash",
        "gemini-2.0-pro",
        "gemini-2.0-flash-thinking",
    ],
)
def test_deprecated_gemini_models_are_rejected(deprecated_model: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, gemini_generation_model=deprecated_model)


@pytest.mark.parametrize(
    "bad_origins",
    [
        "*",
        "http://localhost:5173,*",
        "https://*.example.com",
        "localhost:5173",
        "https://app.example.com/dashboard",
        "",
    ],
)
def test_invalid_or_wildcard_cors_is_rejected(bad_origins: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, cors_origins=bad_origins)


def test_cors_normalizes_and_deduplicates_dev_and_prod_origins() -> None:
    cfg = Settings(
        _env_file=None,
        cors_origins=(
            "http://localhost:5173/, http://localhost:3000, "
            "https://app.nexora.dev/, http://localhost:5173"
        ),
    )
    assert cfg.cors_origin_list == [
        "http://localhost:5173",
        "http://localhost:3000",
        "https://app.nexora.dev",
    ]


def test_placeholder_secrets_report_unconfigured() -> None:
    cfg = Settings(
        _env_file=None,
        database_url="postgresql+psycopg://USER:PASSWORD@ep-your-project-pooler.aws.neon.tech/db",
        clerk_secret_key="sk_test_replace_with_your_clerk_secret_key",
        gemini_api_key="your_gemini_api_key",
        r2_account_id="your_cloudflare_account_id",
        r2_access_key_id="your_r2_access_key_id",
        r2_secret_access_key="your_r2_secret_access_key",
        r2_bucket_name="nexora-documents",
    )
    assert cfg.is_database_configured is False
    assert cfg.is_clerk_configured is False
    assert cfg.is_gemini_configured is False
    assert cfg.is_r2_configured is False


def test_embedding_dimensions_respect_pgvector_hnsw_limit() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, embedding_dimensions=3072)


def test_api_v1_prefix_is_normalized() -> None:
    cfg = Settings(_env_file=None, api_v1_prefix="api/v1/")
    assert cfg.api_v1_prefix == "/api/v1"
