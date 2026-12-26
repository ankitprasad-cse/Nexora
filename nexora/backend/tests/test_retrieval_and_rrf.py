"""Unit tests for RRF fusion, deduplication, threshold behavior, snippets, and SQL scoping."""

from __future__ import annotations

import uuid

import pytest

from app.services.retrieval_math import (
    RetrievalCandidate,
    build_safe_snippet,
    cosine_distance_to_similarity,
    fuse_rrf_rankings,
    normalize_query_text,
)


def _cand(
    chunk_id: uuid.UUID | None = None,
    *,
    score: float = 0.8,
    content: str = "Vector retrieval with PostgreSQL pgvector and HNSW cosine indexing.",
) -> RetrievalCandidate:
    return RetrievalCandidate(
        chunk_id=chunk_id or uuid.uuid4(),
        document_id=uuid.uuid4(),
        document_title="Architecture Spec",
        collection_id=None,
        doc_format="pdf",
        chunk_index=0,
        page_or_slide_number=1,
        heading_path="Overview",
        content=content,
        score=score,
    )


def test_rrf_scores_top_dual_and_single_channel_candidates() -> None:
    both_top = uuid.uuid4()
    sem_only = uuid.uuid4()
    kw_only = uuid.uuid4()

    fused = fuse_rrf_rankings(
        [_cand(both_top, score=0.92), _cand(sem_only, score=0.71)],
        [_cand(both_top, score=0.88), _cand(kw_only, score=0.64)],
        rrf_k=60,
    )

    assert len(fused) == 3
    assert fused[0].chunk_id == both_top
    assert fused[0].match_type == "hybrid"
    assert fused[0].score == pytest.approx(1.0)
    assert fused[0].semantic_rank == 1
    assert fused[0].keyword_rank == 1

    by_id = {item.chunk_id: item for item in fused}
    expected_rank2 = (1.0 / 62.0) / (2.0 / 61.0)
    assert by_id[sem_only].match_type == "semantic"
    assert by_id[sem_only].score == pytest.approx(expected_rank2)
    assert by_id[sem_only].keyword_score is None
    assert by_id[sem_only].keyword_rank is None

    # Keyword-only candidate is preserved with honest provenance even without semantic score.
    assert by_id[kw_only].match_type == "keyword"
    assert by_id[kw_only].score == pytest.approx(expected_rank2)
    assert by_id[kw_only].semantic_score is None
    assert by_id[kw_only].semantic_rank is None


def test_rrf_deduplicates_duplicate_chunks_and_breaks_ties_deterministically() -> None:
    cid_low = uuid.UUID("00000000-0000-0000-0000-000000000001")
    cid_high = uuid.UUID("00000000-0000-0000-0000-000000000002")

    fused = fuse_rrf_rankings(
        [_cand(cid_high, score=0.5), _cand(cid_high, score=0.9)],
        [_cand(cid_low, score=0.5), _cand(cid_low, score=0.9)],
        rrf_k=60,
    )

    assert len(fused) == 2
    assert fused[0].score == pytest.approx(0.5)
    assert fused[1].score == pytest.approx(0.5)
    # Identical RRF and channel scores break deterministically by chunk_id string.
    assert fused[0].chunk_id == cid_low
    assert fused[1].chunk_id == cid_high


def test_fusion_before_pagination_preserves_promoted_hybrid_hit() -> None:
    # A candidate ranked #3 in semantic and #2 in keyword beats #1 semantic-only after fusion.
    sem_only_1 = uuid.uuid4()
    sem_only_2 = uuid.uuid4()
    promoted = uuid.uuid4()

    fused = fuse_rrf_rankings(
        [_cand(sem_only_1, score=0.95), _cand(sem_only_2, score=0.90), _cand(promoted, score=0.60)],
        [_cand(promoted, score=0.75)],
        rrf_k=60,
    )

    page_1 = fused[0:1]
    assert page_1[0].chunk_id == promoted
    assert page_1[0].match_type == "hybrid"


def test_similarity_conversion_boundaries() -> None:
    assert cosine_distance_to_similarity(0.0) == 1.0
    assert cosine_distance_to_similarity(0.65) == pytest.approx(0.35)
    assert cosine_distance_to_similarity(1.0) == 0.0
    assert cosine_distance_to_similarity(1.8) == 0.0
    assert cosine_distance_to_similarity(-0.2) == 1.0
    assert cosine_distance_to_similarity(float("nan")) == 0.0


def test_safe_snippet_is_plain_text_bounded_and_centers_on_match() -> None:
    raw = (
        "Intro <script>alert(1)</script> "
        + ("background context words " * 25)
        + "PostgreSQL hybrid RRF ranking combines semantic cosine vectors with FTS. "
        + ("trailing filler words " * 20)
    )
    snippet = build_safe_snippet(raw, "hybrid RRF ranking", max_chars=180)
    assert len(snippet) <= 180
    assert "hybrid RRF ranking" in snippet
    assert "<mark>" not in snippet
    assert "<b>" not in snippet

    assert normalize_query_text("  hello\x00\tworld  ", max_chars=50) == "hello world"
    with pytest.raises(ValueError):
        normalize_query_text("   \x00  ", max_chars=50)


def test_chunk_repository_sql_enforces_pre_rank_tenant_and_status_filters() -> None:
    from app.models.enums import DocumentFormat
    from app.repositories.tenant import ChunkRepository

    repo = ChunkRepository(session=None)  # type: ignore[arg-type]
    ws_id = uuid.uuid4()
    col_id = uuid.uuid4()
    doc_id = uuid.uuid4()
    tag_id = uuid.uuid4()

    sem_sql = str(
        repo.build_similarity_query(
            workspace_id=ws_id,
            query_embedding=[0.1] * 1536,
            limit=6,
            offset=0,
            min_similarity=0.35,
            collection_id=col_id,
            document_ids=[doc_id],
            doc_format=DocumentFormat.PDF,
            tag_ids=[tag_id],
        )
    )
    assert "JOIN documents" in sem_sql
    assert "document_chunks.workspace_id =" in sem_sql
    assert "documents.workspace_id =" in sem_sql
    assert "documents.upload_status =" in sem_sql
    assert "documents.storage_verified IS true" in sem_sql
    assert "documents.processing_status =" in sem_sql
    assert "documents.collection_id =" in sem_sql
    assert "document_tags" in sem_sql
    assert "tags.workspace_id =" in sem_sql
    assert "ORDER BY distance ASC, document_chunks.id ASC" in sem_sql

    kw_sql = str(
        repo.build_keyword_query(
            workspace_id=ws_id,
            search_text="vector search",
            limit=6,
            offset=0,
            collection_id=col_id,
            tag_ids=[tag_id],
        )
    )
    assert "websearch_to_tsquery" in kw_sql
    assert "ts_rank_cd" in kw_sql
    assert "document_chunks.workspace_id =" in kw_sql
    assert "documents.workspace_id =" in kw_sql
    assert "ORDER BY rank DESC, document_chunks.id ASC" in kw_sql
