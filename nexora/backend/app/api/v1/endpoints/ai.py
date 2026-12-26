"""Authenticated Gemini AI status and OWNER-gated live connectivity probe endpoints."""

from __future__ import annotations

from fastapi import APIRouter

from app.api.deps import (
    AiDiagnosticsServiceDep,
    AiRateLimitDep,
    CurrentUserDep,
    GeneralRateLimitDep,
    OwnerAccessDep,
)
from app.schemas.ai import GeminiProbeRequest, GeminiProbeResponse, GeminiStatusResponse

router = APIRouter()


@router.get(
    "/ai/status",
    response_model=GeminiStatusResponse,
    summary="Read-only authenticated Gemini configuration and SDK status (no external call)",
)
def get_ai_status(
    _current_user: CurrentUserDep,
    _rate_limit: GeneralRateLimitDep,
    diagnostics: AiDiagnosticsServiceDep,
) -> GeminiStatusResponse:
    return diagnostics.get_status()


@router.post(
    "/workspaces/{workspace_id}/ai/probe",
    response_model=GeminiProbeResponse,
    summary="Run an opt-in live Gemini probe (workspace OWNER only; per-process cooldown)",
)
def run_ai_probe(
    payload: GeminiProbeRequest,
    access: OwnerAccessDep,
    _rate_limit: AiRateLimitDep,
    diagnostics: AiDiagnosticsServiceDep,
) -> GeminiProbeResponse:
    return diagnostics.run_probe(
        workspace_id=access.workspace_id,
        user_id=access.user.id,
        include_complex_model=payload.include_complex_model,
        include_embedding=payload.include_embedding,
    )
