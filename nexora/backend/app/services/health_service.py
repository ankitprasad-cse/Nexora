"""Honest backend health and readiness service.

Never fabricates connectivity: each external dependency is reported accurately as
``connected``, ``unreachable``, ``configured``, or ``unconfigured``.
"""

from __future__ import annotations

from datetime import UTC, datetime

from app import __version__
from app.db.session import check_database_connection
from app.schemas.common import (
    HealthResponse,
    LivenessResponse,
    ReadinessResponse,
    ServiceReadiness,
)
from app.services.base import BaseService


class HealthService(BaseService):
    """Reports real process liveness, database reachability, and service config flags."""

    def get_liveness(self) -> LivenessResponse:
        return LivenessResponse(
            status="ok",
            service=self.settings.app_name,
            version=__version__,
            timestamp=datetime.now(UTC),
        )

    def get_health(self) -> HealthResponse:
        db_status = check_database_connection(self.settings)
        # Process is healthy when DB is connected; otherwise honestly report degraded.
        overall = "ok" if db_status == "connected" else "degraded"
        return HealthResponse(
            status=overall,
            service=self.settings.app_name,
            version=__version__,
            environment=self.settings.app_env,
            database=db_status,
            timestamp=datetime.now(UTC),
        )

    def get_readiness(self) -> ReadinessResponse:
        db_status = check_database_connection(self.settings)
        services = ServiceReadiness(
            database=db_status,
            clerk_auth="configured" if self.settings.is_clerk_configured else "unconfigured",
            cloudflare_r2="configured" if self.settings.is_r2_configured else "unconfigured",
            gemini_api="configured" if self.settings.is_gemini_configured else "unconfigured",
        )
        all_ready = (
            services.database == "connected"
            and services.clerk_auth == "configured"
            and services.cloudflare_r2 == "configured"
            and services.gemini_api == "configured"
        )
        return ReadinessResponse(
            status="ready" if all_ready else "degraded",
            service=self.settings.app_name,
            version=__version__,
            services=services,
            timestamp=datetime.now(UTC),
        )
