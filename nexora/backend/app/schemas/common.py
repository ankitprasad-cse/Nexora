"""Shared Pydantic schemas for errors, pagination, and health checks."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class ErrorResponse(BaseModel):
    """Consistent error envelope returned by all exception handlers."""

    code: str
    message: str
    detail: str
    request_id: str
    details: Any | None = None


class PaginationParams(BaseModel):
    """Reusable offset/limit pagination parameters."""

    limit: int = Field(default=25, ge=1, le=100)
    offset: int = Field(default=0, ge=0)


class ServiceReadiness(BaseModel):
    """Honest configuration status for each external service dependency."""

    database: Literal["connected", "unreachable", "unconfigured"]
    clerk_auth: Literal["configured", "unconfigured"]
    cloudflare_r2: Literal["configured", "unconfigured"]
    gemini_api: Literal["configured", "unconfigured"]


class HealthResponse(BaseModel):
    """Response payload for GET /api/v1/health.

    Compatible with the frontend ``HealthResponse`` TypeScript interface.
    """

    model_config = ConfigDict(from_attributes=True)

    status: Literal["ok", "degraded"]
    service: str
    version: str
    environment: str
    database: Literal["connected", "unreachable", "unconfigured"]
    timestamp: datetime


class LivenessResponse(BaseModel):
    """Minimal process liveness check for container/orchestrator probes."""

    status: Literal["ok"]
    service: str
    version: str
    timestamp: datetime


class ReadinessResponse(BaseModel):
    """Detailed readiness report without fabricating external connectivity."""

    status: Literal["ready", "degraded"]
    service: str
    version: str
    services: ServiceReadiness
    timestamp: datetime
