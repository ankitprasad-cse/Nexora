"""Workspace-isolated Phase 14 services: Summarization, Quiz Generator, and Comparison.

Security and concurrency invariants across all three services:
- Every document is verified in the caller's authorized workspace via ``DocumentRepository``
  before reading chunks (nonexistent and foreign-workspace IDs both return ``404``).
- Unsupported formats return ``422``; unuploaded, unverified, or unindexed docs return ``409``.
- Read transactions are closed (``session.rollback()``) BEFORE any external Gemini API call.
- Zero silent model fallback; optional ``use_complex_model=True`` routes explicitly to
  ``tier="complex"`` (``gemini-4-neon``) and propagates errors deterministically.
- Audit log metadata records only IDs, counts, model name, and flags — never raw document
  content, prompts, or generated text.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.exceptions import (
    ConflictError,
    NexoraError,
    ResourceNotFoundError,
    UnprocessableDocumentError,
)
from app.models.enums import DocumentFormat, DocumentUploadStatus, ProcessingStatus
from app.models.identity import User
from app.models.knowledge import Document
from app.repositories.identity import ActivityLogRepository
from app.repositories.tenant import ChunkRepository, DocumentRepository
from app.schemas.study_tools import (
    ComparisonDifferenceResponse,
    ComparisonDocumentFindingResponse,
    ComparisonGapResponse,
    ComparisonSimilarityResponse,
    DocumentComparisonResponse,
    DocumentCoverageResponse,
    DocumentSummaryResponse,
    QuizGenerationResponse,
    QuizQuestionResponse,
    StudyCitationResponse,
)
from app.services.base import BaseService
from app.services.gemini_core import GeminiServiceError
from app.services.gemini_generation_service import GeminiGenerationService
from app.services.study_tools_grounding import (
    COMPARE_JSON_SCHEMA,
    COMPARE_SYSTEM_INSTRUCTION,
    INSUFFICIENT_COMPARE_MESSAGE,
    INSUFFICIENT_QUIZ_MESSAGE,
    INSUFFICIENT_SUMMARY_MESSAGE,
    MAX_COMPARE_CONTEXT_CHARS,
    MAX_QUIZ_CONTEXT_CHARS,
    MAX_SUMMARY_CONTEXT_CHARS,
    QUIZ_JSON_SCHEMA,
    QUIZ_SYSTEM_INSTRUCTION,
    SUMMARY_JSON_SCHEMA,
    SUMMARY_SYSTEM_INSTRUCTION,
    DocumentCoverage,
    QuizDifficulty,
    StudyChunkInput,
    VerifiedStudyCitation,
    allocate_comparison_sources,
    build_comparison_prompt,
    build_quiz_prompt,
    build_summary_prompt,
    select_document_chunks_evenly,
    verify_comparison_response,
    verify_quiz_response,
    verify_summary_response,
)

logger = logging.getLogger("nexora.study_tools")

SUPPORTED_STUDY_FORMATS: frozenset[DocumentFormat] = frozenset(
    {
        DocumentFormat.PDF,
        DocumentFormat.DOCX,
        DocumentFormat.PPTX,
        DocumentFormat.TXT,
        DocumentFormat.MD,
    }
)


def _to_citation_response(cit: VerifiedStudyCitation) -> StudyCitationResponse:
    return StudyCitationResponse(
        source_ref=cit.source_ref,
        chunk_id=cit.chunk_id,
        document_id=cit.document_id,
        document_title=cit.document_title,
        page_or_slide_number=cit.page_or_slide_number,
        heading_path=cit.heading_path,
        excerpt=cit.excerpt,
        excerpt_type=cit.excerpt_type,
    )


def _to_coverage_response(cov: DocumentCoverage) -> DocumentCoverageResponse:
    return DocumentCoverageResponse(
        document_id=cov.document_id,
        document_title=cov.document_title,
        included_chunks=cov.included_chunks,
        total_chunks=cov.total_chunks,
        truncated=cov.truncated,
    )


class _StudyToolSupport(BaseService):
    """Shared authorization, chunk loading, transaction release, and audit helpers."""

    def __init__(
        self,
        session: Session,
        generation_service: GeminiGenerationService,
        settings: Settings | None = None,
    ) -> None:
        super().__init__(settings)
        self.session = session
        self.generation = generation_service
        self.documents = DocumentRepository(session)
        self.chunks = ChunkRepository(session)
        self.audit = ActivityLogRepository(session)

    def _require_ready_document(
        self,
        *,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
    ) -> tuple[uuid.UUID, str]:
        doc: Document | None = self.documents.get_in_workspace(
            document_id,
            workspace_id=workspace_id,
        )
        if doc is None:
            raise ResourceNotFoundError("Document was not found in this workspace.")
        if doc.format not in SUPPORTED_STUDY_FORMATS:
            raise UnprocessableDocumentError(
                f"Document format '{doc.format}' is not supported for AI study tools.",
                code="UNSUPPORTED_DOCUMENT_FORMAT",
            )
        is_ready = (
            doc.upload_status == DocumentUploadStatus.UPLOADED
            and bool(doc.storage_verified)
            and doc.processing_status == ProcessingStatus.INDEXED
        )
        if not is_ready:
            raise ConflictError(
                "The selected document is not indexed yet.",
                code="DOCUMENT_NOT_INDEXED",
            )
        return doc.id, doc.title

    def _load_study_chunks(
        self,
        *,
        workspace_id: uuid.UUID,
        document_id: uuid.UUID,
    ) -> list[StudyChunkInput]:
        rows = self.chunks.list_for_document(
            workspace_id=workspace_id,
            document_id=document_id,
            limit=self.settings.ingestion_max_chunks_per_document,
        )
        return [
            StudyChunkInput(
                chunk_id=chunk.id,
                chunk_workspace_id=chunk.workspace_id,
                document_id=doc.id,
                document_workspace_id=doc.workspace_id,
                document_title=doc.title,
                chunk_index=chunk.chunk_index,
                page_or_slide_number=chunk.page_or_slide_number,
                heading_path=chunk.heading_path,
                content=chunk.content,
            )
            for chunk, doc in rows
        ]

    def _release_read_transaction(self) -> None:
        self.session.rollback()

    def _record_audit(
        self,
        *,
        workspace_id: uuid.UUID,
        actor_id: uuid.UUID,
        action: str,
        resource_type: str,
        resource_id: uuid.UUID | None,
        metadata: dict[str, object],
    ) -> None:
        try:
            self.audit.record(
                workspace_id=workspace_id,
                actor_user_id=actor_id,
                action=action,
                resource_type=resource_type,
                resource_id=resource_id,
                metadata=metadata,
            )
            self.session.commit()
        except Exception:
            self.session.rollback()
            raise


class SummarizationService(_StudyToolSupport):
    """Feature 1 — Source-grounded structured document summarization."""

    def summarize(
        self,
        *,
        workspace_id: uuid.UUID,
        actor: User,
        document_id: uuid.UUID,
        focus: str | None = None,
    ) -> DocumentSummaryResponse:
        doc_id, doc_title = self._require_ready_document(
            workspace_id=workspace_id,
            document_id=document_id,
        )
        chunk_inputs = self._load_study_chunks(workspace_id=workspace_id, document_id=doc_id)
        self._release_read_transaction()

        max_chars = min(MAX_SUMMARY_CONTEXT_CHARS, self.settings.gemini_max_prompt_chars // 2)
        sources, coverage = select_document_chunks_evenly(
            chunk_inputs,
            workspace_id=workspace_id,
            max_context_chars=max_chars,
        )
        coverage = DocumentCoverage(
            document_id=doc_id,
            document_title=doc_title,
            included_chunks=coverage.included_chunks,
            total_chunks=coverage.total_chunks,
            truncated=coverage.truncated,
            included_chars=coverage.included_chars,
        )

        if not sources:
            return DocumentSummaryResponse(
                workspace_id=workspace_id,
                document_id=doc_id,
                document_title=doc_title,
                model=self.settings.gemini_generation_model,
                summary=INSUFFICIENT_SUMMARY_MESSAGE,
                key_points=[],
                takeaways=[],
                insufficient_evidence=True,
                coverage=_to_coverage_response(coverage),
                citations=[],
            )

        prompt = build_summary_prompt(
            document_title=doc_title,
            sources=sources,
            truncated=coverage.truncated,
            focus=focus,
        )
        gen_result = self.generation.generate_json(
            prompt,
            schema=SUMMARY_JSON_SCHEMA,
            system_instruction=SUMMARY_SYSTEM_INSTRUCTION,
            tier="default",
            store=False,
        )
        try:
            verified = verify_summary_response(
                gen_result.data,
                sources=sources,
                workspace_id=workspace_id,
                fallback_query=focus or doc_title,
                excerpt_max_chars=self.settings.rag_chat_excerpt_max_chars,
            )
        except ValueError as exc:
            raise GeminiServiceError(
                "Gemini returned a JSON response that violated the summary schema.",
                code="GEMINI_INVALID_OUTPUT",
                status_code=502,
                retryable=False,
            ) from exc

        self._record_audit(
            workspace_id=workspace_id,
            actor_id=actor.id,
            action="ai.summarized",
            resource_type="document",
            resource_id=doc_id,
            metadata={
                "model": gen_result.model,
                "included_chunks": coverage.included_chunks,
                "truncated": coverage.truncated,
                "insufficient_evidence": verified.insufficient_evidence,
            },
        )
        logger.debug(
            "Document summarized workspace=%s doc=%s chunks=%d/%d insufficient=%s",
            workspace_id,
            doc_id,
            coverage.included_chunks,
            coverage.total_chunks,
            verified.insufficient_evidence,
        )
        return DocumentSummaryResponse(
            workspace_id=workspace_id,
            document_id=doc_id,
            document_title=doc_title,
            model=gen_result.model,
            summary=verified.summary,
            key_points=verified.key_points,
            takeaways=verified.takeaways,
            insufficient_evidence=verified.insufficient_evidence,
            coverage=_to_coverage_response(coverage),
            citations=[_to_citation_response(c) for c in verified.citations],
        )


class QuizGeneratorService(_StudyToolSupport):
    """Feature 2 — Source-grounded multiple-choice quiz generator."""

    def generate_quiz(
        self,
        *,
        workspace_id: uuid.UUID,
        actor: User,
        document_id: uuid.UUID,
        question_count: int = 5,
        difficulty: QuizDifficulty = "medium",
        focus: str | None = None,
    ) -> QuizGenerationResponse:
        doc_id, doc_title = self._require_ready_document(
            workspace_id=workspace_id,
            document_id=document_id,
        )
        chunk_inputs = self._load_study_chunks(workspace_id=workspace_id, document_id=doc_id)
        self._release_read_transaction()

        max_chars = min(MAX_QUIZ_CONTEXT_CHARS, self.settings.gemini_max_prompt_chars // 2)
        sources, coverage = select_document_chunks_evenly(
            chunk_inputs,
            workspace_id=workspace_id,
            max_context_chars=max_chars,
        )
        coverage = DocumentCoverage(
            document_id=doc_id,
            document_title=doc_title,
            included_chunks=coverage.included_chunks,
            total_chunks=coverage.total_chunks,
            truncated=coverage.truncated,
            included_chars=coverage.included_chars,
        )

        if not sources:
            return QuizGenerationResponse(
                workspace_id=workspace_id,
                document_id=doc_id,
                document_title=doc_title,
                model=self.settings.gemini_generation_model,
                difficulty=difficulty,
                requested_count=question_count,
                returned_count=0,
                insufficient_evidence=True,
                notice=INSUFFICIENT_QUIZ_MESSAGE,
                coverage=_to_coverage_response(coverage),
                questions=[],
            )

        prompt = build_quiz_prompt(
            document_title=doc_title,
            sources=sources,
            question_count=question_count,
            difficulty=difficulty,
            truncated=coverage.truncated,
            focus=focus,
        )
        gen_result = self.generation.generate_json(
            prompt,
            schema=QUIZ_JSON_SCHEMA,
            system_instruction=QUIZ_SYSTEM_INSTRUCTION,
            tier="default",
            store=False,
        )
        try:
            verified = verify_quiz_response(
                gen_result.data,
                sources=sources,
                workspace_id=workspace_id,
                question_count=question_count,
                difficulty=difficulty,
                excerpt_max_chars=self.settings.rag_chat_excerpt_max_chars,
            )
        except ValueError as exc:
            raise GeminiServiceError(
                "Gemini returned a JSON response that violated the quiz schema.",
                code="GEMINI_INVALID_OUTPUT",
                status_code=502,
                retryable=False,
            ) from exc

        self._record_audit(
            workspace_id=workspace_id,
            actor_id=actor.id,
            action="ai.quiz_generated",
            resource_type="document",
            resource_id=doc_id,
            metadata={
                "model": gen_result.model,
                "difficulty": difficulty,
                "requested_count": question_count,
                "returned_count": len(verified.questions),
                "insufficient_evidence": verified.insufficient_evidence,
            },
        )
        return QuizGenerationResponse(
            workspace_id=workspace_id,
            document_id=doc_id,
            document_title=doc_title,
            model=gen_result.model,
            difficulty=verified.difficulty,
            requested_count=question_count,
            returned_count=len(verified.questions),
            insufficient_evidence=verified.insufficient_evidence,
            notice=verified.notice,
            coverage=_to_coverage_response(coverage),
            questions=[
                QuizQuestionResponse(
                    question=q.question,
                    options=q.options,
                    correct_index=q.correct_index,
                    explanation=q.explanation,
                    source_citation=_to_citation_response(q.source_citation),
                )
                for q in verified.questions
            ],
        )


class DocumentComparisonService(_StudyToolSupport):
    """Feature 3 — Bounded, provenance-enforced multi-document comparison."""

    def compare(
        self,
        *,
        workspace_id: uuid.UUID,
        actor: User,
        document_ids: Sequence[uuid.UUID],
        prompt: str,
        use_complex_model: bool = False,
    ) -> DocumentComparisonResponse:
        cleaned_prompt = prompt.strip()
        if not cleaned_prompt:
            raise NexoraError(
                "Comparison prompt cannot be blank.",
                code="VALIDATION_ERROR",
                status_code=422,
            )

        unique_ids: list[uuid.UUID] = []
        seen_ids: set[uuid.UUID] = set()
        for raw_id in document_ids:
            if raw_id not in seen_ids:
                seen_ids.add(raw_id)
                unique_ids.append(raw_id)
        if len(unique_ids) < 2 or len(unique_ids) > 5:
            raise NexoraError(
                "Select between 2 and 5 distinct documents to compare.",
                code="VALIDATION_ERROR",
                status_code=422,
            )

        docs_with_chunks: list[tuple[uuid.UUID, str, list[StudyChunkInput]]] = []
        requested_documents: dict[uuid.UUID, str] = {}
        for raw_id in unique_ids:
            doc_id, doc_title = self._require_ready_document(
                workspace_id=workspace_id,
                document_id=raw_id,
            )
            chunks = self._load_study_chunks(workspace_id=workspace_id, document_id=doc_id)
            docs_with_chunks.append((doc_id, doc_title, chunks))
            requested_documents[doc_id] = doc_title

        self._release_read_transaction()

        total_budget = min(MAX_COMPARE_CONTEXT_CHARS, self.settings.gemini_max_prompt_chars // 2)
        sources, coverage = allocate_comparison_sources(
            docs_with_chunks,
            workspace_id=workspace_id,
            total_max_chars=total_budget,
        )

        target_model = (
            self.settings.gemini_complex_model
            if use_complex_model
            else self.settings.gemini_generation_model
        )
        if not sources:
            return DocumentComparisonResponse(
                workspace_id=workspace_id,
                model=target_model,
                overview=INSUFFICIENT_COMPARE_MESSAGE,
                insufficient_evidence=True,
                similarities=[],
                differences=[],
                missing_or_conflicting=[],
                coverage=[_to_coverage_response(c) for c in coverage],
                citations=[],
            )

        assembled = build_comparison_prompt(
            doc_coverage=coverage,
            sources=sources,
            prompt=cleaned_prompt,
        )
        tier = "complex" if use_complex_model else "default"
        gen_result = self.generation.generate_json(
            assembled,
            schema=COMPARE_JSON_SCHEMA,
            system_instruction=COMPARE_SYSTEM_INSTRUCTION,
            tier=tier,
            store=False,
        )
        try:
            verified = verify_comparison_response(
                gen_result.data,
                sources=sources,
                workspace_id=workspace_id,
                requested_documents=requested_documents,
                prompt=cleaned_prompt,
                excerpt_max_chars=self.settings.rag_chat_excerpt_max_chars,
            )
        except ValueError as exc:
            raise GeminiServiceError(
                "Gemini returned a JSON response that violated the comparison schema.",
                code="GEMINI_INVALID_OUTPUT",
                status_code=502,
                retryable=False,
            ) from exc

        self._record_audit(
            workspace_id=workspace_id,
            actor_id=actor.id,
            action="ai.documents_compared",
            resource_type="workspace",
            resource_id=workspace_id,
            metadata={
                "model": gen_result.model,
                "document_count": len(docs_with_chunks),
                "document_ids": [str(doc_id) for doc_id, _, _ in docs_with_chunks],
                "insufficient_evidence": verified.insufficient_evidence,
            },
        )
        return DocumentComparisonResponse(
            workspace_id=workspace_id,
            model=gen_result.model,
            overview=verified.overview,
            insufficient_evidence=verified.insufficient_evidence,
            similarities=[
                ComparisonSimilarityResponse(
                    point=item.point,
                    citations=[_to_citation_response(c) for c in item.citations],
                )
                for item in verified.similarities
            ],
            differences=[
                ComparisonDifferenceResponse(
                    aspect=item.aspect,
                    findings=[
                        ComparisonDocumentFindingResponse(
                            document_id=f.document_id,
                            document_title=f.document_title,
                            detail=f.detail,
                            citations=[_to_citation_response(c) for c in f.citations],
                        )
                        for f in item.findings
                    ],
                )
                for item in verified.differences
            ],
            missing_or_conflicting=[
                ComparisonGapResponse(
                    topic=gap.topic,
                    kind=gap.kind,
                    detail=gap.detail,
                    affected_document_ids=gap.affected_document_ids,
                    citations=[_to_citation_response(c) for c in gap.citations],
                )
                for gap in verified.missing_or_conflicting
            ],
            coverage=[_to_coverage_response(c) for c in coverage],
            citations=[_to_citation_response(c) for c in verified.citations],
        )
