"""Workspace-scoped Phase 14 AI study-tool endpoints (VIEWER+)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter

from app.api.deps import (
    AiRateLimitDep,
    DocumentComparisonServiceDep,
    QuizGeneratorServiceDep,
    SummarizationServiceDep,
    ViewerAccessDep,
)
from app.schemas.study_tools import (
    CompareDocumentsRequest,
    DocumentComparisonResponse,
    DocumentSummaryResponse,
    GenerateQuizRequest,
    QuizGenerationResponse,
    SummarizeDocumentRequest,
)

router = APIRouter(prefix="/workspaces/{workspace_id}/ai")


@router.post(
    "/summarize/{document_id}",
    response_model=DocumentSummaryResponse,
    summary="Generate a grounded structured summary for an indexed document (VIEWER+)",
)
def summarize_document(
    document_id: uuid.UUID,
    access: ViewerAccessDep,
    _rate_limit: AiRateLimitDep,
    service: SummarizationServiceDep,
    payload: SummarizeDocumentRequest | None = None,
) -> DocumentSummaryResponse:
    return service.summarize(
        workspace_id=access.workspace_id,
        actor=access.user,
        document_id=document_id,
        focus=payload.focus if payload is not None else None,
    )


@router.post(
    "/generate-quiz/{document_id}",
    response_model=QuizGenerationResponse,
    summary="Generate a grounded multiple-choice quiz from an indexed document (VIEWER+)",
)
def generate_quiz(
    document_id: uuid.UUID,
    access: ViewerAccessDep,
    _rate_limit: AiRateLimitDep,
    service: QuizGeneratorServiceDep,
    payload: GenerateQuizRequest | None = None,
) -> QuizGenerationResponse:
    req = payload if payload is not None else GenerateQuizRequest()
    return service.generate_quiz(
        workspace_id=access.workspace_id,
        actor=access.user,
        document_id=document_id,
        question_count=req.question_count,
        difficulty=req.difficulty,
        focus=req.focus,
    )


@router.post(
    "/compare",
    response_model=DocumentComparisonResponse,
    summary="Compare 2–5 indexed documents with per-document provenance (VIEWER+)",
)
def compare_documents(
    payload: CompareDocumentsRequest,
    access: ViewerAccessDep,
    _rate_limit: AiRateLimitDep,
    service: DocumentComparisonServiceDep,
) -> DocumentComparisonResponse:
    return service.compare(
        workspace_id=access.workspace_id,
        actor=access.user,
        document_ids=payload.document_ids,
        prompt=payload.prompt,
        use_complex_model=payload.use_complex_model,
    )
