"""Backend health, liveness, and readiness endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Response, status

from app.api.deps import HealthServiceDep
from app.schemas.common import HealthResponse, LivenessResponse, ReadinessResponse

router = APIRouter(prefix="/health")


@router.get(
    "",
    response_model=HealthResponse,
    summary="Backend health status",
    description=(
        "Reports real service status and Neon PostgreSQL reachability. Returns "
        "'degraded' when DATABASE_URL is unconfigured or unreachable."
    ),
)
def get_health(health_service: HealthServiceDep) -> HealthResponse:
    return health_service.get_health()


@router.get(
    "/live",
    response_model=LivenessResponse,
    summary="Process liveness probe",
    description="Confirms the FastAPI process is running and serving HTTP requests.",
)
def get_liveness(health_service: HealthServiceDep) -> LivenessResponse:
    return health_service.get_liveness()


@router.get(
    "/ready",
    response_model=ReadinessResponse,
    summary="External dependency readiness check",
    description=(
        "Checks Neon PostgreSQL connectivity and reports honest configuration flags "
        "for Clerk, Cloudflare R2, and Gemini API without fabricating availability. "
        "Returns HTTP 503 until all required integrations are configured and connected."
    ),
)
def get_readiness(response: Response, health_service: HealthServiceDep) -> ReadinessResponse:
    readiness = health_service.get_readiness()
    if readiness.status != "ready":
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return readiness
