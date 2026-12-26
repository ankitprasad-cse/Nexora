"""Pydantic schemas for authenticated Gemini AI status and OWNER-gated live probe APIs."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict


class GeminiStatusResponse(BaseModel):
    """Read-only, non-billing Gemini posture returned by GET /api/v1/ai/status.

    Never exposes GEMINI_API_KEY and never infers gemini-4-neon entitlement from
    configuration or a passing gemini-helium probe.
    """

    configured: bool
    default_model: str
    default_model_status: Literal["configured_unverified", "unconfigured"]
    complex_model: str
    complex_model_status: Literal["configured_unverified", "unconfigured"]
    complex_model_policy: Literal["explicit_opt_in"] = "explicit_opt_in"
    embedding_model: str
    embedding_dimensions: int
    store_default: bool = False
    sdk_version: str | None
    sdk_recommended_baseline: str = ">=2.34.0,<3.0.0"
    sdk_meets_baseline: bool
    sdk_supports_interactions: bool
    probe_cooldown_seconds: int
    probe_rate_limit_scope: Literal["per_process"] = "per_process"
    checked_at: datetime


class GeminiProbeRequest(BaseModel):
    """Explicit opt-in parameters for POST /api/v1/workspaces/{workspace_id}/ai/probe."""

    model_config = ConfigDict(extra="forbid")

    include_complex_model: bool = False
    include_embedding: bool = True


class GeminiProbeTargetResult(BaseModel):
    """Independent live connectivity verification outcome for a single Gemini target."""

    target: Literal["default_generation", "complex_generation", "embedding"]
    model: str
    status: Literal["verified", "failed", "skipped"]
    latency_ms: int | None = None
    verified_dimensions: int | None = None
    error_code: str | None = None
    http_status: int | None = None
    message: str | None = None


class GeminiProbeResponse(BaseModel):
    """Aggregate result of an explicit OWNER-triggered Gemini connectivity probe."""

    workspace_id: str
    probe_rate_limit_scope: Literal["per_process"] = "per_process"
    cooldown_seconds: int
    probed_at: datetime
    results: list[GeminiProbeTargetResult]
