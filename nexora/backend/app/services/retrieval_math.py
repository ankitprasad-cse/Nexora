"""Pure stdlib retrieval scoring, RRF fusion, normalization, and safe snippet helpers.

Keeping these helpers free of SQLAlchemy/FastAPI dependencies ensures exact deterministic
behavior is directly testable without database or web-framework overhead.
"""

from __future__ import annotations

import math
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

MatchType = Literal["semantic", "keyword", "hybrid"]

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+")
_WHITESPACE_RE = re.compile(r"\s+")
_TOKEN_RE = re.compile(r"[A-Za-z0-9]{2,}")


@dataclass(frozen=True)
class RetrievalCandidate:
    """Intermediate pre-filtered chunk candidate from a single retrieval channel."""

    chunk_id: uuid.UUID
    document_id: uuid.UUID
    document_title: str
    collection_id: uuid.UUID | None
    doc_format: str
    chunk_index: int
    page_or_slide_number: int | None
    heading_path: str | None
    content: str
    score: float


@dataclass(frozen=True)
class FusedRetrievalResult:
    """Deduplicated hybrid retrieval result with honest per-channel provenance."""

    chunk_id: uuid.UUID
    document_id: uuid.UUID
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
    match_type: MatchType


def clamp_unit_score(value: float) -> float:
    """Clamp a finite numeric score into ``[0.0, 1.0]`` (non-finite maps to ``0.0``)."""
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(numeric):
        return 0.0
    if numeric < 0.0:
        return 0.0
    if numeric > 1.0:
        return 1.0
    return numeric


def cosine_distance_to_similarity(distance: float) -> float:
    """Convert pgvector cosine distance (``0..2``) to unit similarity (``0..1``)."""
    try:
        numeric = float(distance)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(numeric):
        return 0.0
    return clamp_unit_score(1.0 - numeric)


def normalize_query_text(query: str, *, max_chars: int) -> str:
    """Strip control characters, collapse whitespace, and enforce length bounds."""
    if max_chars < 1:
        raise ValueError("max_chars must be positive.")
    cleaned = _CONTROL_CHAR_RE.sub(" ", query)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if not cleaned:
        raise ValueError("Search query cannot be blank.")
    if len(cleaned) > max_chars:
        raise ValueError(f"Search query exceeds maximum length of {max_chars} characters.")
    return cleaned


def build_safe_snippet(content: str, query: str, *, max_chars: int = 320) -> str:
    """Return a plain-text, bounded excerpt centered near the first query token match.

    Never injects HTML markup (no ``<b>``/``<mark>`` tags) so frontend rendering remains
    immune to markup injection from untrusted document content.
    """
    cleaned = _CONTROL_CHAR_RE.sub(" ", content)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if not cleaned:
        return ""
    if max_chars < 16:
        return cleaned[: max(0, max_chars)]
    if len(cleaned) <= max_chars:
        return cleaned

    lower_cleaned = cleaned.lower()
    match_pos = -1
    for token in _TOKEN_RE.findall(query.lower()):
        pos = lower_cleaned.find(token)
        if pos != -1:
            match_pos = pos
            break

    # Reserve up to 6 characters for leading/trailing "..." markers when slicing.
    inner_budget = max_chars - 6
    if match_pos == -1:
        window_end = inner_budget
        space_idx = cleaned.rfind(" ", max(0, inner_budget - 40), inner_budget)
        if space_idx > inner_budget // 2:
            window_end = space_idx
        return cleaned[:window_end].rstrip() + "..."

    start = max(0, match_pos - inner_budget // 3)
    end = min(len(cleaned), start + inner_budget)
    if end - start < inner_budget and start > 0:
        start = max(0, end - inner_budget)

    if start > 0:
        next_space = cleaned.find(" ", start, min(len(cleaned), start + 24))
        if next_space != -1 and next_space < match_pos:
            start = next_space + 1
    if end < len(cleaned):
        prev_space = cleaned.rfind(" ", max(start, end - 24), end)
        if prev_space != -1 and prev_space > match_pos:
            end = prev_space

    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(cleaned) else ""
    snippet = f"{prefix}{cleaned[start:end].strip()}{suffix}"
    if len(snippet) > max_chars:
        return snippet[: max_chars - 3].rstrip() + "..."
    return snippet


def _dedupe_ranked(
    candidates: Sequence[RetrievalCandidate],
) -> list[tuple[int, RetrievalCandidate]]:
    """Assign contiguous 1-based ranks to unique chunks, preserving first-seen rank order."""
    seen: set[uuid.UUID] = set()
    ranked: list[tuple[int, RetrievalCandidate]] = []
    for candidate in candidates:
        if candidate.chunk_id in seen:
            continue
        seen.add(candidate.chunk_id)
        ranked.append((len(ranked) + 1, candidate))
    return ranked


def fuse_rrf_rankings(
    semantic_candidates: Sequence[RetrievalCandidate],
    keyword_candidates: Sequence[RetrievalCandidate],
    *,
    rrf_k: int = 60,
) -> list[FusedRetrievalResult]:
    """Combine pre-filtered semantic and keyword rankings via Reciprocal Rank Fusion.

    - ``rrf_raw(d) = 1/(k + rank_sem(d)) + 1/(k + rank_kw(d))`` (missing term = 0)
    - Normalized score divides by ``2 / (k + 1)`` so #1 in both channels equals ``1.0``
      and #1 in a single channel equals ``0.5``.
    - Keyword-only candidates are NEVER dropped for lacking a semantic score above threshold;
      they preserve ``semantic_score=None``, ``semantic_rank=None``, ``match_type="keyword"``.
    - Duplicate ``chunk_id`` entries within a channel are deduplicated defensively before
      scoring so they can never inflate rank scores.
    - Ordering is deterministic across ties using ``chunk_id``.
    """
    if rrf_k < 1:
        raise ValueError("rrf_k must be at least 1.")

    semantic_by_id: dict[uuid.UUID, tuple[int, RetrievalCandidate]] = {
        cand.chunk_id: (rank, cand) for rank, cand in _dedupe_ranked(semantic_candidates)
    }
    keyword_by_id: dict[uuid.UUID, tuple[int, RetrievalCandidate]] = {
        cand.chunk_id: (rank, cand) for rank, cand in _dedupe_ranked(keyword_candidates)
    }

    max_possible = 2.0 / (rrf_k + 1)
    fused_rows: list[tuple[float, FusedRetrievalResult]] = []
    all_ids = set(semantic_by_id.keys()) | set(keyword_by_id.keys())

    for chunk_id in all_ids:
        sem_entry = semantic_by_id.get(chunk_id)
        kw_entry = keyword_by_id.get(chunk_id)

        rrf_raw = 0.0
        sem_rank: int | None = None
        sem_score: float | None = None
        kw_rank: int | None = None
        kw_score: float | None = None

        if sem_entry is not None:
            sem_rank, sem_cand = sem_entry
            sem_score = clamp_unit_score(sem_cand.score)
            rrf_raw += 1.0 / (rrf_k + sem_rank)
        else:
            sem_cand = None

        if kw_entry is not None:
            kw_rank, kw_cand = kw_entry
            kw_score = clamp_unit_score(kw_cand.score)
            rrf_raw += 1.0 / (rrf_k + kw_rank)
        else:
            kw_cand = None

        base = sem_cand if sem_cand is not None else kw_cand
        assert base is not None

        if sem_entry is not None and kw_entry is not None:
            match_type: MatchType = "hybrid"
        elif sem_entry is not None:
            match_type = "semantic"
        else:
            match_type = "keyword"

        normalized = clamp_unit_score(rrf_raw / max_possible)
        fused_rows.append(
            (
                rrf_raw,
                FusedRetrievalResult(
                    chunk_id=base.chunk_id,
                    document_id=base.document_id,
                    document_title=base.document_title,
                    collection_id=base.collection_id,
                    doc_format=base.doc_format,
                    chunk_index=base.chunk_index,
                    page_or_slide_number=base.page_or_slide_number,
                    heading_path=base.heading_path,
                    content=base.content,
                    score=normalized,
                    semantic_score=sem_score,
                    keyword_score=kw_score,
                    semantic_rank=sem_rank,
                    keyword_rank=kw_rank,
                    match_type=match_type,
                ),
            )
        )

    # Sort purely by RRF score (without mixing uncalibrated channel scales),
    # breaking exact ties deterministically by chunk_id.
    fused_rows.sort(key=lambda item: (-item[0], str(item[1].chunk_id)))
    return [item[1] for item in fused_rows]
