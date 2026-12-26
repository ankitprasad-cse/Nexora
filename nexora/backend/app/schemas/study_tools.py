"""Pydantic v2 request and response schemas for Phase 14 study tools."""

from __future__ import annotations

import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.services.study_tools_grounding import (
    MAX_COMPARE_DOCS,
    MAX_COMPARE_PROMPT_CHARS,
    MAX_FOCUS_CHARS,
    MAX_QUIZ_QUESTIONS,
    MIN_COMPARE_DOCS,
    MIN_QUIZ_QUESTIONS,
    ComparisonGapKind,
    QuizDifficulty,
)


class StudyCitationResponse(BaseModel):
    source_ref: str
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    document_title: str
    page_or_slide_number: int | None
    heading_path: str | None
    excerpt: str
    excerpt_type: Literal["verbatim_quote", "server_excerpt"]


class DocumentCoverageResponse(BaseModel):
    document_id: uuid.UUID
    document_title: str
    included_chunks: int
    total_chunks: int
    truncated: bool


class SummarizeDocumentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    focus: str | None = Field(default=None, max_length=MAX_FOCUS_CHARS)


class DocumentSummaryResponse(BaseModel):
    workspace_id: uuid.UUID
    document_id: uuid.UUID
    document_title: str
    model: str
    summary: str
    key_points: list[str]
    takeaways: list[str]
    insufficient_evidence: bool
    coverage: DocumentCoverageResponse
    citations: list[StudyCitationResponse]


class GenerateQuizRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question_count: int = Field(default=5, ge=MIN_QUIZ_QUESTIONS, le=MAX_QUIZ_QUESTIONS)
    difficulty: QuizDifficulty = "medium"
    focus: str | None = Field(default=None, max_length=MAX_FOCUS_CHARS)


class QuizQuestionResponse(BaseModel):
    question: str
    options: list[str]
    correct_index: int
    explanation: str
    source_citation: StudyCitationResponse


class QuizGenerationResponse(BaseModel):
    workspace_id: uuid.UUID
    document_id: uuid.UUID
    document_title: str
    model: str
    difficulty: QuizDifficulty
    requested_count: int
    returned_count: int
    insufficient_evidence: bool
    notice: str | None
    coverage: DocumentCoverageResponse
    questions: list[QuizQuestionResponse]


class CompareDocumentsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_ids: list[uuid.UUID] = Field(
        min_length=MIN_COMPARE_DOCS,
        max_length=MAX_COMPARE_DOCS,
    )
    prompt: str = Field(min_length=1, max_length=MAX_COMPARE_PROMPT_CHARS)
    use_complex_model: bool = False

    @field_validator("document_ids")
    @classmethod
    def ensure_unique_document_ids(cls, value: list[uuid.UUID]) -> list[uuid.UUID]:
        deduped: list[uuid.UUID] = []
        seen: set[uuid.UUID] = set()
        for doc_id in value:
            if doc_id not in seen:
                seen.add(doc_id)
                deduped.append(doc_id)
        if len(deduped) < MIN_COMPARE_DOCS:
            raise ValueError(
                f"Provide at least {MIN_COMPARE_DOCS} distinct document IDs to compare."
            )
        return deduped

    @field_validator("prompt")
    @classmethod
    def strip_prompt(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Comparison prompt cannot be blank.")
        return cleaned


class ComparisonSimilarityResponse(BaseModel):
    point: str
    citations: list[StudyCitationResponse]


class ComparisonDocumentFindingResponse(BaseModel):
    document_id: uuid.UUID
    document_title: str
    detail: str
    citations: list[StudyCitationResponse]


class ComparisonDifferenceResponse(BaseModel):
    aspect: str
    findings: list[ComparisonDocumentFindingResponse]


class ComparisonGapResponse(BaseModel):
    topic: str
    kind: ComparisonGapKind
    detail: str
    affected_document_ids: list[uuid.UUID]
    citations: list[StudyCitationResponse]


class DocumentComparisonResponse(BaseModel):
    workspace_id: uuid.UUID
    model: str
    overview: str
    insufficient_evidence: bool
    similarities: list[ComparisonSimilarityResponse]
    differences: list[ComparisonDifferenceResponse]
    missing_or_conflicting: list[ComparisonGapResponse]
    coverage: list[DocumentCoverageResponse]
    citations: list[StudyCitationResponse]
