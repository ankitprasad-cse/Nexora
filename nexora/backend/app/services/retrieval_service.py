"""Workspace-isolated semantic, keyword, and RRF hybrid retrieval service."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.exceptions import NexoraError, ResourceNotFoundError
from app.models.enums import DocumentFormat
from app.models.knowledge import Document, DocumentChunk
from app.repositories.tenant import ChunkRepository, CollectionRepository
from app.schemas.retrieval import RetrievalResultItem, RetrievalSearchResponse
from app.services.base import BaseService
from app.services.embedding_service import GeminiEmbeddingService
from app.services.retrieval_math import (
    RetrievalCandidate,
    build_safe_snippet,
    clamp_unit_score,
    cosine_distance_to_similarity,
    fuse_rrf_rankings,
    normalize_query_text,
)

logger = logging.getLogger("nexora.retrieval")

_MAX_HYBRID_POOL_CAP = 250


@dataclass(frozen=True)
class RetrievedRagChunk:
    """Full authorized chunk payload returned internally to Phase 11 RAG chat."""

    chunk_id: uuid.UUID
    chunk_workspace_id: uuid.UUID
    document_id: uuid.UUID
    document_workspace_id: uuid.UUID
    document_title: str
    collection_id: uuid.UUID | None
    doc_format: str
    chunk_index: int
    page_or_slide_number: int | None
    heading_path: str | None
    content: str
    score: float
    semantic_score: float | None
    keyword_score: float | None
    semantic_rank: int | None
    keyword_rank: int | None
    match_type: str


def _to_candidate(
    chunk: DocumentChunk,
    doc: Document,
    score: float,
) -> RetrievalCandidate:
    return RetrievalCandidate(
        chunk_id=chunk.id,
        document_id=doc.id,
        document_title=doc.title,
        collection_id=doc.collection_id,
        doc_format=doc.format.value,
        chunk_index=chunk.chunk_index,
        page_or_slide_number=chunk.page_or_slide_number,
        heading_path=chunk.heading_path,
        content=chunk.content,
        score=score,
    )


class RetrievalService(BaseService):
    """Coordinates pre-filtered pgvector semantic, FTS keyword, and RRF hybrid search.

    Security & honesty guarantees:
    - Always verifies optional ``collection_id`` belongs to the authorized workspace.
    - All SQL candidate queries enforce tenant, upload-verified, and indexed filters
      BEFORE ranking.
    - Never silently degrades semantic/hybrid search to keyword-only when Gemini is
      unconfigured, rate-limited, or unavailable.
    - Applies ``RAG_MIN_SIMILARITY_SCORE`` exclusively to semantic candidate eligibility;
      keyword-only hits are preserved honestly in hybrid mode.
    - Never logs raw query text or document chunk content.
    """

    def __init__(
        self,
        session: Session,
        embedding_service: GeminiEmbeddingService,
        settings: Settings | None = None,
    ) -> None:
        super().__init__(settings)
        self.session = session
        self.embeddings = embedding_service
        self.chunks = ChunkRepository(session)
        self.collections = CollectionRepository(session)

    def _require_collection_in_workspace(
        self,
        *,
        workspace_id: uuid.UUID,
        collection_id: uuid.UUID | None,
    ) -> None:
        if collection_id is None:
            return
        if not self.collections.exists_in_workspace(
            collection_id=collection_id,
            workspace_id=workspace_id,
        ):
            raise ResourceNotFoundError("Collection was not found in this workspace.")

    def _normalize_query(self, query: str, *, max_chars: int) -> str:
        try:
            return normalize_query_text(query, max_chars=max_chars)
        except ValueError as exc:
            raise NexoraError(
                str(exc),
                code="INVALID_SEARCH_QUERY",
                status_code=422,
            ) from exc

    def _resolve_limit(self, limit: int | None) -> int:
        return self.settings.rag_top_k if limit is None else limit

    def _resolve_min_similarity(self, min_similarity: float | None) -> float:
        if min_similarity is None:
            return self.settings.rag_min_similarity_score
        return min_similarity

    def _resolve_hybrid_pool_size(self, *, limit: int, offset: int) -> int:
        return min(
            _MAX_HYBRID_POOL_CAP,
            max(self.settings.rag_candidate_pool_size, limit + offset),
        )

    def search_semantic(
        self,
        *,
        workspace_id: uuid.UUID,
        query: str,
        collection_id: uuid.UUID | None = None,
        document_ids: Sequence[uuid.UUID] | None = None,
        doc_format: DocumentFormat | None = None,
        tag_ids: Sequence[uuid.UUID] | None = None,
        min_similarity: float | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> RetrievalSearchResponse:
        cleaned_query = self._normalize_query(
            query,
            max_chars=self.settings.gemini_max_query_chars,
        )
        self._require_collection_in_workspace(
            workspace_id=workspace_id,
            collection_id=collection_id,
        )

        resolved_limit = self._resolve_limit(limit)
        threshold = self._resolve_min_similarity(min_similarity)

        # Fail honestly via GeminiServiceError — never fall back silently.
        query_vector = self.embeddings.embed_query(cleaned_query)
        rows = self.chunks.search_semantic(
            workspace_id=workspace_id,
            query_embedding=query_vector,
            limit=resolved_limit,
            offset=offset,
            min_similarity=threshold,
            collection_id=collection_id,
            document_ids=document_ids,
            doc_format=doc_format,
            tag_ids=tag_ids,
        )

        results: list[RetrievalResultItem] = []
        for idx, (chunk, doc, distance) in enumerate(rows, start=1):
            sim = cosine_distance_to_similarity(distance)
            results.append(
                RetrievalResultItem(
                    chunk_id=chunk.id,
                    document_id=doc.id,
                    document_title=doc.title,
                    collection_id=doc.collection_id,
                    format=doc.format,
                    chunk_index=chunk.chunk_index,
                    page_or_slide_number=chunk.page_or_slide_number,
                    heading_path=chunk.heading_path,
                    snippet=build_safe_snippet(
                        chunk.content,
                        cleaned_query,
                        max_chars=self.settings.rag_snippet_max_chars,
                    ),
                    score=sim,
                    semantic_score=sim,
                    keyword_score=None,
                    semantic_rank=offset + idx,
                    keyword_rank=None,
                    match_type="semantic",
                )
            )

        logger.debug(
            "Semantic search completed for workspace=%s returned=%d",
            workspace_id,
            len(results),
        )
        return RetrievalSearchResponse(
            mode="semantic",
            workspace_id=workspace_id,
            query=cleaned_query,
            total_returned=len(results),
            limit=resolved_limit,
            offset=offset,
            min_similarity_applied=threshold,
            rrf_k=None,
            results=results,
        )

    def search_keyword(
        self,
        *,
        workspace_id: uuid.UUID,
        query: str,
        collection_id: uuid.UUID | None = None,
        document_ids: Sequence[uuid.UUID] | None = None,
        doc_format: DocumentFormat | None = None,
        tag_ids: Sequence[uuid.UUID] | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> RetrievalSearchResponse:
        cleaned_query = self._normalize_query(query, max_chars=500)
        self._require_collection_in_workspace(
            workspace_id=workspace_id,
            collection_id=collection_id,
        )

        resolved_limit = self._resolve_limit(limit)
        rows = self.chunks.search_keyword(
            workspace_id=workspace_id,
            search_text=cleaned_query,
            limit=resolved_limit,
            offset=offset,
            collection_id=collection_id,
            document_ids=document_ids,
            doc_format=doc_format,
            tag_ids=tag_ids,
        )

        results: list[RetrievalResultItem] = []
        for idx, (chunk, doc, rank_score) in enumerate(rows, start=1):
            kw = clamp_unit_score(rank_score)
            results.append(
                RetrievalResultItem(
                    chunk_id=chunk.id,
                    document_id=doc.id,
                    document_title=doc.title,
                    collection_id=doc.collection_id,
                    format=doc.format,
                    chunk_index=chunk.chunk_index,
                    page_or_slide_number=chunk.page_or_slide_number,
                    heading_path=chunk.heading_path,
                    snippet=build_safe_snippet(
                        chunk.content,
                        cleaned_query,
                        max_chars=self.settings.rag_snippet_max_chars,
                    ),
                    score=kw,
                    semantic_score=None,
                    keyword_score=kw,
                    semantic_rank=None,
                    keyword_rank=offset + idx,
                    match_type="keyword",
                )
            )

        logger.debug(
            "Keyword search completed for workspace=%s returned=%d",
            workspace_id,
            len(results),
        )
        return RetrievalSearchResponse(
            mode="keyword",
            workspace_id=workspace_id,
            query=cleaned_query,
            total_returned=len(results),
            limit=resolved_limit,
            offset=offset,
            min_similarity_applied=None,
            rrf_k=None,
            results=results,
        )

    def search_hybrid(
        self,
        *,
        workspace_id: uuid.UUID,
        query: str,
        collection_id: uuid.UUID | None = None,
        document_ids: Sequence[uuid.UUID] | None = None,
        doc_format: DocumentFormat | None = None,
        tag_ids: Sequence[uuid.UUID] | None = None,
        min_similarity: float | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> RetrievalSearchResponse:
        cleaned_query = self._normalize_query(
            query,
            max_chars=self.settings.gemini_max_query_chars,
        )
        self._require_collection_in_workspace(
            workspace_id=workspace_id,
            collection_id=collection_id,
        )

        resolved_limit = self._resolve_limit(limit)
        threshold = self._resolve_min_similarity(min_similarity)
        pool_size = self._resolve_hybrid_pool_size(limit=resolved_limit, offset=offset)
        rrf_k = self.settings.rag_rrf_k

        # Fail honestly via GeminiServiceError — never silently degrade to keyword-only.
        query_vector = self.embeddings.embed_query(cleaned_query)

        # Retrieve complete bounded semantic and keyword candidate pools independently.
        # min_similarity applies strictly to semantic candidate eligibility; keyword-only
        # candidates remain eligible and preserve honest match provenance after fusion.
        sem_rows = self.chunks.search_semantic(
            workspace_id=workspace_id,
            query_embedding=query_vector,
            limit=pool_size,
            offset=0,
            min_similarity=threshold,
            collection_id=collection_id,
            document_ids=document_ids,
            doc_format=doc_format,
            tag_ids=tag_ids,
        )
        kw_rows = self.chunks.search_keyword(
            workspace_id=workspace_id,
            search_text=cleaned_query,
            limit=pool_size,
            offset=0,
            collection_id=collection_id,
            document_ids=document_ids,
            doc_format=doc_format,
            tag_ids=tag_ids,
        )

        sem_candidates = [
            _to_candidate(chunk, doc, cosine_distance_to_similarity(distance))
            for chunk, doc, distance in sem_rows
        ]
        kw_candidates = [
            _to_candidate(chunk, doc, clamp_unit_score(rank_score))
            for chunk, doc, rank_score in kw_rows
        ]

        fused = fuse_rrf_rankings(
            sem_candidates,
            kw_candidates,
            rrf_k=rrf_k,
        )
        # Apply final pagination ONLY after fusing the complete bounded candidate pools.
        page = fused[offset : offset + resolved_limit]

        results = [
            RetrievalResultItem(
                chunk_id=item.chunk_id,
                document_id=item.document_id,
                document_title=item.document_title,
                collection_id=item.collection_id,
                format=DocumentFormat(item.doc_format),
                chunk_index=item.chunk_index,
                page_or_slide_number=item.page_or_slide_number,
                heading_path=item.heading_path,
                snippet=build_safe_snippet(
                    item.content,
                    cleaned_query,
                    max_chars=self.settings.rag_snippet_max_chars,
                ),
                score=item.score,
                semantic_score=item.semantic_score,
                keyword_score=item.keyword_score,
                semantic_rank=item.semantic_rank,
                keyword_rank=item.keyword_rank,
                match_type=item.match_type,
            )
            for item in page
        ]

        logger.debug(
            "Hybrid search completed for workspace=%s sem_pool=%d kw_pool=%d returned=%d",
            workspace_id,
            len(sem_candidates),
            len(kw_candidates),
            len(results),
        )
        return RetrievalSearchResponse(
            mode="hybrid",
            workspace_id=workspace_id,
            query=cleaned_query,
            total_returned=len(results),
            limit=resolved_limit,
            offset=offset,
            min_similarity_applied=threshold,
            rrf_k=rrf_k,
            results=results,
        )

    def retrieve_chunks_for_rag(
        self,
        *,
        workspace_id: uuid.UUID,
        query: str,
        collection_id: uuid.UUID | None = None,
        document_ids: Sequence[uuid.UUID] | None = None,
        top_k: int | None = None,
        min_similarity: float | None = None,
    ) -> list[RetrievedRagChunk]:
        """Return full pre-filtered chunk passages using Phase 10's hybrid RRF pipeline.

        Reuses identical workspace, verified/indexed, scope, embedding, and RRF logic
        without truncating chunk content to search preview snippets.
        """
        cleaned_query = self._normalize_query(
            query,
            max_chars=self.settings.gemini_max_query_chars,
        )
        self._require_collection_in_workspace(
            workspace_id=workspace_id,
            collection_id=collection_id,
        )

        resolved_limit = self.settings.rag_chat_top_k if top_k is None else max(1, top_k)
        threshold = self._resolve_min_similarity(min_similarity)
        pool_size = self._resolve_hybrid_pool_size(limit=resolved_limit, offset=0)

        # Fail honestly via GeminiServiceError — zero silent fallback to keyword-only.
        query_vector = self.embeddings.embed_query(cleaned_query)

        sem_rows = self.chunks.search_semantic(
            workspace_id=workspace_id,
            query_embedding=query_vector,
            limit=pool_size,
            offset=0,
            min_similarity=threshold,
            collection_id=collection_id,
            document_ids=document_ids,
        )
        kw_rows = self.chunks.search_keyword(
            workspace_id=workspace_id,
            search_text=cleaned_query,
            limit=pool_size,
            offset=0,
            collection_id=collection_id,
            document_ids=document_ids,
        )

        ws_by_chunk: dict[uuid.UUID, tuple[uuid.UUID, uuid.UUID]] = {}
        sem_candidates: list[RetrievalCandidate] = []
        for chunk, doc, distance in sem_rows:
            ws_by_chunk[chunk.id] = (chunk.workspace_id, doc.workspace_id)
            sem_candidates.append(
                _to_candidate(chunk, doc, cosine_distance_to_similarity(distance))
            )

        kw_candidates: list[RetrievalCandidate] = []
        for chunk, doc, rank_score in kw_rows:
            ws_by_chunk[chunk.id] = (chunk.workspace_id, doc.workspace_id)
            kw_candidates.append(_to_candidate(chunk, doc, clamp_unit_score(rank_score)))

        fused = fuse_rrf_rankings(
            sem_candidates,
            kw_candidates,
            rrf_k=self.settings.rag_rrf_k,
        )

        results: list[RetrievedRagChunk] = []
        for item in fused[:resolved_limit]:
            chunk_ws_id, doc_ws_id = ws_by_chunk[item.chunk_id]
            # Defense-in-depth: never return chunks whose owning workspace disagrees.
            if chunk_ws_id != workspace_id or doc_ws_id != workspace_id:
                continue
            results.append(
                RetrievedRagChunk(
                    chunk_id=item.chunk_id,
                    chunk_workspace_id=chunk_ws_id,
                    document_id=item.document_id,
                    document_workspace_id=doc_ws_id,
                    document_title=item.document_title,
                    collection_id=item.collection_id,
                    doc_format=item.doc_format,
                    chunk_index=item.chunk_index,
                    page_or_slide_number=item.page_or_slide_number,
                    heading_path=item.heading_path,
                    content=item.content,
                    score=item.score,
                    semantic_score=item.semantic_score,
                    keyword_score=item.keyword_score,
                    semantic_rank=item.semantic_rank,
                    keyword_rank=item.keyword_rank,
                    match_type=item.match_type,
                )
            )
        return results
