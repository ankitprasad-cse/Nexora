"""Centralized environment configuration using Pydantic Settings.

All secrets are loaded exclusively from environment variables (or backend/.env in
local development) and wrapped in ``SecretStr`` so they are masked in logs and reprs.
External services are never assumed to be connected until real, non-placeholder
credentials are supplied.
"""

from __future__ import annotations

import hmac
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Literal
from urllib.parse import urlparse

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.client_ip import IPNetwork, parse_trusted_proxy_cidrs

# Verified deprecated/prohibited Gemini model IDs (Safeguard #1).
DEPRECATED_GEMINI_MODELS = frozenset(
    {
        "gemini-1.5-flash",
        "gemini-1.5-pro",
        "gemini-pro",
        "gemini-2.0-flash",
        "gemini-2.0-pro",
        "gemini-2.0-flash-thinking",
    }
)

_PLACEHOLDER_MARKERS = (
    "replace_with",
    "your_cloudflare",
    "your_r2_",
    "your_gemini_",
    "my_gemini_api_key",
    "ep-your-project",
    "user:password",
)


def _is_real_secret(value: SecretStr | None) -> bool:
    """Return True only when a secret is set and not an .env.example template."""
    if value is None:
        return False
    raw = value.get_secret_value().strip()
    if not raw:
        return False
    lowered = raw.lower()
    return not any(marker in lowered for marker in _PLACEHOLDER_MARKERS)


def _is_real_text(value: str | None) -> bool:
    if not value:
        return False
    stripped = value.strip()
    if not stripped:
        return False
    lowered = stripped.lower()
    return not any(marker in lowered for marker in _PLACEHOLDER_MARKERS)


class Settings(BaseSettings):
    """Typed runtime settings for the Nexora FastAPI backend."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # --- Application ---
    app_name: str = "Nexora API"
    app_env: Literal["development", "staging", "production", "test"] = "development"
    api_v1_prefix: str = "/api/v1"
    cors_origins: str = "http://localhost:5173,http://localhost:3000"
    max_upload_size_mb: int = Field(default=25, ge=1, le=200)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    # --- Neon PostgreSQL + pgvector ---
    database_url: SecretStr | None = None
    database_url_direct: SecretStr | None = None
    db_pool_size: int = Field(default=5, ge=1, le=30)
    db_max_overflow: int = Field(default=5, ge=0, le=30)
    db_pool_timeout_seconds: int = Field(default=10, ge=2, le=60)
    db_echo: bool = False

    # --- Clerk Authentication ---
    clerk_secret_key: SecretStr | None = None
    clerk_webhook_signing_secret: SecretStr | None = None
    clerk_authorized_parties: str = "http://localhost:5173,http://localhost:3000"
    clerk_issuer: str | None = None
    clerk_audience: str | None = None
    clerk_jwt_key: SecretStr | None = None
    clerk_webhook_max_body_bytes: int = Field(default=262_144, ge=1_024, le=1_048_576)

    # --- Cloudflare R2 (S3-Compatible Object Storage) ---
    r2_account_id: str | None = None
    r2_access_key_id: SecretStr | None = None
    r2_secret_access_key: SecretStr | None = None
    r2_bucket_name: str | None = None
    r2_presigned_url_ttl_seconds: int = Field(default=900, ge=60, le=3600)
    r2_presigned_upload_ttl_seconds: int = Field(default=600, ge=60, le=1800)
    r2_stale_upload_ttl_hours: int = Field(default=24, ge=1, le=168)
    r2_connect_timeout_seconds: int = Field(default=3, ge=1, le=30)
    r2_read_timeout_seconds: int = Field(default=5, ge=1, le=60)
    r2_delete_max_attempts: int = Field(default=3, ge=1, le=5)
    r2_delete_retry_base_delay_seconds: float = Field(default=0.25, ge=0.05, le=5.0)

    # --- Trusted Proxy Client-IP Resolution (Phase 17) ---
    trusted_proxy_cidrs: str = ""
    trusted_proxy_max_xff_hops: int = Field(default=16, ge=1, le=64)
    trusted_proxy_max_xff_bytes: int = Field(default=2048, ge=64, le=8192)

    # --- Durable Cloudflare R2 Orphan-Deletion Outbox (Phase 17) ---
    r2_outbox_enabled: bool = True
    r2_outbox_poll_interval_seconds: int = Field(default=30, ge=5, le=3_600)
    r2_outbox_lease_seconds: int = Field(default=120, ge=30, le=1_800)
    r2_outbox_max_attempts: int = Field(default=10, ge=1, le=50)
    r2_outbox_batch_size: int = Field(default=20, ge=1, le=100)
    r2_outbox_completed_retention_days: int = Field(default=7, ge=1, le=365)
    r2_outbox_backoff_base_seconds: int = Field(default=15, ge=1, le=300)
    r2_outbox_backoff_max_seconds: int = Field(default=3_600, ge=30, le=86_400)

    # --- Sliding-Window Rate Limiting (Memory Default / Postgres Phase 17) ---
    rate_limit_enabled: bool = True
    rate_limit_backend: Literal["memory", "postgres"] = "memory"
    rate_limit_hmac_secret: SecretStr | None = None
    rate_limit_hmac_secret_previous: SecretStr | None = None
    rate_limit_hmac_previous_expires_at: datetime | None = None
    rate_limit_hmac_key_version: int = Field(default=1, ge=1, le=32_767)
    rate_limit_prune_interval_seconds: int = Field(default=30, ge=1, le=3_600)
    rate_limit_prune_batch_size: int = Field(default=500, ge=10, le=5_000)
    rate_limit_db_lock_timeout_ms: int = Field(default=1000, ge=100, le=10_000)
    rate_limit_db_statement_timeout_ms: int = Field(default=1500, ge=100, le=15_000)
    rate_limit_ai_per_window: int = Field(default=20, ge=1, le=1_000)
    rate_limit_ai_window_seconds: int = Field(default=60, ge=1, le=3_600)
    rate_limit_ai_global_limit: int = Field(default=120, ge=1, le=10_000)
    rate_limit_ai_max_keys: int = Field(default=2_000, ge=1, le=50_000)
    rate_limit_invite_user_limit: int = Field(default=10, ge=1, le=500)
    rate_limit_invite_ip_limit: int = Field(default=20, ge=1, le=500)
    rate_limit_invite_window_seconds: int = Field(default=300, ge=1, le=3_600)
    rate_limit_invite_global_limit: int = Field(default=100, ge=1, le=10_000)
    rate_limit_invite_max_keys: int = Field(default=2_000, ge=1, le=50_000)
    rate_limit_invite_user_max_keys: int | None = Field(default=None, ge=1, le=50_000)
    rate_limit_invite_ip_max_keys: int | None = Field(default=None, ge=1, le=50_000)
    rate_limit_webhook_ip_limit: int = Field(default=60, ge=1, le=2_000)
    rate_limit_webhook_window_seconds: int = Field(default=60, ge=1, le=3_600)
    rate_limit_webhook_global_limit: int = Field(default=300, ge=1, le=20_000)
    rate_limit_webhook_max_keys: int = Field(default=1_000, ge=1, le=50_000)
    rate_limit_compute_per_window: int = Field(default=60, ge=1, le=2_000)
    rate_limit_compute_window_seconds: int = Field(default=60, ge=1, le=3_600)
    rate_limit_compute_global_limit: int = Field(default=300, ge=1, le=20_000)
    rate_limit_compute_max_keys: int = Field(default=2_000, ge=1, le=50_000)
    rate_limit_general_per_window: int = Field(default=180, ge=1, le=5_000)
    rate_limit_general_window_seconds: int = Field(default=60, ge=1, le=3_600)
    rate_limit_general_global_limit: int = Field(default=1_000, ge=1, le=50_000)
    rate_limit_general_max_keys: int = Field(default=4_000, ge=1, le=50_000)

    # --- Google Gemini API (Server-side only) ---
    gemini_api_key: SecretStr | None = None
    gemini_generation_model: str = "gemini-helium"
    gemini_complex_model: str = "gemini-4-neon"
    gemini_embedding_model: str = "gemini-embedding-2"
    embedding_dimensions: int = Field(default=1536, ge=128, le=2000)
    gemini_generation_timeout_seconds: int = Field(default=60, ge=5, le=300)
    gemini_generation_max_retries: int = Field(default=2, ge=0, le=5)
    gemini_retry_base_delay_seconds: float = Field(default=1.0, ge=0.1, le=30.0)
    gemini_retry_max_delay_seconds: float = Field(default=10.0, ge=0.5, le=60.0)
    gemini_default_thinking_level: Literal["minimal", "low", "medium", "high"] | None = None
    gemini_max_prompt_chars: int = Field(default=100_000, ge=1_000, le=500_000)
    gemini_max_query_chars: int = Field(default=4_000, ge=64, le=16_000)
    gemini_probe_cooldown_seconds: int = Field(default=30, ge=0, le=300)

    # --- RAG & Processing Defaults ---
    rag_chunk_size_tokens: int = Field(default=500, ge=100, le=2000)
    rag_chunk_overlap_tokens: int = Field(default=80, ge=0, le=500)
    rag_top_k: int = Field(default=6, ge=1, le=25)
    # Initial uncalibrated heuristic for semantic candidate eligibility only;
    # calibrate against a real Neon corpus evaluation set during Phase 16.
    rag_min_similarity_score: float = Field(default=0.35, ge=0.0, le=1.0)
    rag_rrf_k: int = Field(default=60, ge=1, le=200)
    rag_candidate_pool_size: int = Field(default=40, ge=10, le=200)
    rag_snippet_max_chars: int = Field(default=320, ge=80, le=1000)
    rag_chat_top_k: int = Field(default=6, ge=1, le=12)
    rag_chat_max_context_chars: int = Field(default=18_000, ge=1_000, le=80_000)
    rag_chat_max_history_turns: int = Field(default=6, ge=0, le=20)
    rag_chat_max_message_chars: int = Field(default=2_000, ge=64, le=8_000)
    rag_chat_excerpt_max_chars: int = Field(default=420, ge=80, le=1_000)
    max_processing_retries: int = Field(default=3, ge=0, le=10)
    ingestion_recovery_enabled: bool = True
    ingestion_recovery_interval_seconds: int = Field(default=30, ge=5, le=3600)
    ingestion_recovery_batch_size: int = Field(default=10, ge=1, le=100)
    ingestion_lease_seconds: int = Field(default=300, ge=30, le=1800)
    ingestion_lease_renew_interval_seconds: int = Field(default=60, ge=10, le=600)
    ingestion_retry_base_delay_seconds: int = Field(default=10, ge=1, le=300)
    ingestion_retry_max_delay_seconds: int = Field(default=300, ge=10, le=3600)
    ingestion_embedding_batch_size: int = Field(default=64, ge=1, le=128)
    ingestion_embedding_timeout_seconds: int = Field(default=45, ge=5, le=180)
    ingestion_max_pdf_pages: int = Field(default=500, ge=1, le=2000)
    ingestion_max_pptx_slides: int = Field(default=300, ge=1, le=1000)
    ingestion_max_extracted_chars: int = Field(default=2_000_000, ge=10_000, le=10_000_000)
    ingestion_max_chunks_per_document: int = Field(default=1500, ge=10, le=5000)

    @field_validator("api_v1_prefix")
    @classmethod
    def validate_api_prefix(cls, value: str) -> str:
        cleaned = "/" + value.strip("/")
        if cleaned == "/":
            raise ValueError("API_V1_PREFIX cannot be empty or '/'.")
        return cleaned

    @field_validator("gemini_generation_model", "gemini_complex_model", "gemini_embedding_model")
    @classmethod
    def reject_deprecated_gemini_models(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("Gemini model ID cannot be empty.")
        if normalized.lower() in DEPRECATED_GEMINI_MODELS:
            raise ValueError(
                f"Gemini model '{normalized}' is deprecated and disallowed. "
                "Use a verified active model ID such as 'gemini-helium', "
                "'gemini-4-neon', or 'gemini-embedding-2'."
            )
        return normalized

    @field_validator("cors_origins")
    @classmethod
    def validate_cors_origins(cls, value: str) -> str:
        raw_items = [item.strip().rstrip("/") for item in value.split(",") if item.strip()]
        if not raw_items:
            raise ValueError("CORS_ORIGINS must specify at least one explicit http/https origin.")

        normalized: list[str] = []
        for origin in raw_items:
            if "*" in origin:
                raise ValueError(
                    "Wildcard CORS origins (including partial patterns like '*.example.com') "
                    "are prohibited on authenticated APIs. List explicit origins instead."
                )
            parsed = urlparse(origin)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.netloc
                or parsed.path
                or parsed.params
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError(
                    f"Invalid CORS origin '{origin}'. Use scheme://host[:port] with no path."
                )
            if origin not in normalized:
                normalized.append(origin)

        return ",".join(normalized)

    @field_validator("clerk_authorized_parties")
    @classmethod
    def validate_clerk_authorized_parties(cls, value: str) -> str:
        raw_items = [item.strip().rstrip("/") for item in value.split(",") if item.strip()]
        normalized: list[str] = []
        for origin in raw_items:
            if "*" in origin:
                raise ValueError(
                    "Wildcard Clerk authorized parties are prohibited. List explicit origins."
                )
            parsed = urlparse(origin)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.netloc
                or parsed.path
                or parsed.params
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError(
                    f"Invalid Clerk authorized party '{origin}'. Use scheme://host[:port]."
                )
            if origin not in normalized:
                normalized.append(origin)
        return ",".join(normalized)

    @field_validator("trusted_proxy_cidrs")
    @classmethod
    def validate_trusted_proxy_cidrs(cls, value: str) -> str:
        networks = parse_trusted_proxy_cidrs(value)
        return ",".join(str(net) for net in networks)

    @model_validator(mode="after")
    def validate_rate_limit_security(self) -> Settings:
        """Enforce HMAC secret strength, staging/production parity, and rotation rules."""
        min_bytes = 32
        current = self.rate_limit_hmac_secret
        previous = self.rate_limit_hmac_secret_previous
        prev_expires_at = self.rate_limit_hmac_previous_expires_at
        raw_cur: bytes | None = None
        raw_prev: bytes | None = None

        if current is not None:
            if not _is_real_secret(current):
                raise ValueError(
                    "RATE_LIMIT_HMAC_SECRET must be a real, non-placeholder secret value."
                )
            raw_cur = current.get_secret_value().strip().encode("utf-8")
            if len(raw_cur) < min_bytes:
                raise ValueError(
                    "RATE_LIMIT_HMAC_SECRET must be at least 32 bytes (256 bits) long."
                )

        if previous is not None:
            if not _is_real_secret(previous):
                raise ValueError(
                    "RATE_LIMIT_HMAC_SECRET_PREVIOUS must be a real, non-placeholder secret value."
                )
            raw_prev = previous.get_secret_value().strip().encode("utf-8")
            if len(raw_prev) < min_bytes:
                raise ValueError(
                    "RATE_LIMIT_HMAC_SECRET_PREVIOUS must be at least 32 bytes (256 bits) long."
                )
            if current is None or raw_cur is None:
                raise ValueError(
                    "RATE_LIMIT_HMAC_SECRET_PREVIOUS cannot be set without RATE_LIMIT_HMAC_SECRET."
                )
            if hmac.compare_digest(raw_cur, raw_prev):
                raise ValueError(
                    "RATE_LIMIT_HMAC_SECRET_PREVIOUS must differ from RATE_LIMIT_HMAC_SECRET."
                )
            if self.rate_limit_hmac_key_version < 2:
                raise ValueError(
                    "RATE_LIMIT_HMAC_KEY_VERSION must be >= 2 when "
                    "RATE_LIMIT_HMAC_SECRET_PREVIOUS is set."
                )

        if prev_expires_at is not None:
            if previous is None:
                raise ValueError(
                    "RATE_LIMIT_HMAC_PREVIOUS_EXPIRES_AT cannot be set without "
                    "RATE_LIMIT_HMAC_SECRET_PREVIOUS."
                )
            if prev_expires_at.tzinfo is None or prev_expires_at.utcoffset() is None:
                raise ValueError(
                    "RATE_LIMIT_HMAC_PREVIOUS_EXPIRES_AT must be a timezone-aware ISO timestamp."
                )
            now_utc = datetime.now(UTC)
            max_overlap = timedelta(seconds=self.max_rate_limit_window_seconds)
            if prev_expires_at.astimezone(UTC) - now_utc > max_overlap:
                raise ValueError(
                    "RATE_LIMIT_HMAC_PREVIOUS_EXPIRES_AT overlap exceeds the maximum active "
                    f"rate-limit window ({self.max_rate_limit_window_seconds}s)."
                )

        if self.rate_limit_backend == "postgres" and current is None:
            raise ValueError(
                "RATE_LIMIT_HMAC_SECRET (>= 32 bytes) is required when "
                "RATE_LIMIT_BACKEND='postgres'."
            )

        if self.app_env in {"staging", "production"} and current is None:
            raise ValueError(
                f"RATE_LIMIT_HMAC_SECRET (>= 32 bytes) is required when APP_ENV='{self.app_env}'."
            )

        if self.r2_outbox_backoff_max_seconds < self.r2_outbox_backoff_base_seconds:
            raise ValueError(
                "R2_OUTBOX_BACKOFF_MAX_SECONDS must be >= R2_OUTBOX_BACKOFF_BASE_SECONDS."
            )

        return self

    @property
    def trusted_proxy_network_list(self) -> tuple[IPNetwork, ...]:
        return parse_trusted_proxy_cidrs(self.trusted_proxy_cidrs)

    @property
    def effective_invite_user_max_keys(self) -> int:
        if self.rate_limit_invite_user_max_keys is not None:
            return self.rate_limit_invite_user_max_keys
        return self.rate_limit_invite_max_keys

    @property
    def effective_invite_ip_max_keys(self) -> int:
        if self.rate_limit_invite_ip_max_keys is not None:
            return self.rate_limit_invite_ip_max_keys
        return self.rate_limit_invite_max_keys

    @property
    def max_rate_limit_window_seconds(self) -> int:
        return max(
            self.rate_limit_ai_window_seconds,
            self.rate_limit_invite_window_seconds,
            self.rate_limit_webhook_window_seconds,
            self.rate_limit_compute_window_seconds,
            self.rate_limit_general_window_seconds,
        )

    @property
    def cors_origin_list(self) -> list[str]:
        return [item.strip().rstrip("/") for item in self.cors_origins.split(",") if item.strip()]

    @property
    def clerk_authorized_party_list(self) -> list[str]:
        return [
            item.strip().rstrip("/")
            for item in self.clerk_authorized_parties.split(",")
            if item.strip()
        ]

    @property
    def is_database_configured(self) -> bool:
        return _is_real_secret(self.database_url)

    @property
    def is_direct_database_configured(self) -> bool:
        return _is_real_secret(self.database_url_direct)

    @property
    def is_clerk_configured(self) -> bool:
        return _is_real_secret(self.clerk_secret_key)

    @property
    def is_clerk_webhook_configured(self) -> bool:
        return _is_real_secret(self.clerk_webhook_signing_secret)

    @property
    def is_r2_configured(self) -> bool:
        return (
            _is_real_text(self.r2_account_id)
            and _is_real_secret(self.r2_access_key_id)
            and _is_real_secret(self.r2_secret_access_key)
            and _is_real_text(self.r2_bucket_name)
        )

    @property
    def is_gemini_configured(self) -> bool:
        return _is_real_secret(self.gemini_api_key)

    def get_database_url(self) -> str | None:
        if not self.is_database_configured or self.database_url is None:
            return None
        return self.database_url.get_secret_value().strip()

    def get_direct_database_url(self) -> str | None:
        if self.is_direct_database_configured and self.database_url_direct is not None:
            return self.database_url_direct.get_secret_value().strip()
        return self.get_database_url()


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached singleton settings instance."""
    return Settings()
