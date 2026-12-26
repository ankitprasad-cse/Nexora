"""Deterministic, structure-aware chunking preserving page/slide and heading provenance."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass

from app.services.document_parser import ExtractedSegment, IngestionError

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


@dataclass(frozen=True)
class DocumentChunkDraft:
    """Prepared chunk awaiting Gemini embedding generation and atomic DB storage."""

    chunk_index: int
    content: str
    page_or_slide_number: int | None
    heading_path: str | None
    token_count: int
    content_sha256: str


def estimate_tokens(text: str) -> int:
    """Estimate token count deterministically without downloading external tokenizers."""
    stripped = text.strip()
    if not stripped:
        return 0
    char_est = math.ceil(len(stripped) / 4)
    word_est = math.ceil(len(stripped.split()) * 1.3)
    return max(1, char_est, word_est)


def _split_oversized_text(text: str, target_tokens: int) -> list[str]:
    """Break an oversized paragraph on sentence boundaries, then word boundaries."""
    if estimate_tokens(text) <= target_tokens:
        return [text.strip()]

    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(text) if s.strip()]
    units: list[str] = []
    for sentence in sentences:
        if estimate_tokens(sentence) <= target_tokens:
            units.append(sentence)
            continue
        words = sentence.split()
        max_words = max(10, int(target_tokens * 0.7))
        for i in range(0, len(words), max_words):
            units.append(" ".join(words[i : i + max_words]))

    packed: list[str] = []
    current: list[str] = []
    current_tokens = 0
    for unit in units:
        u_tokens = estimate_tokens(unit)
        if current and current_tokens + u_tokens > target_tokens:
            packed.append(" ".join(current))
            current = [unit]
            current_tokens = u_tokens
        else:
            current.append(unit)
            current_tokens += u_tokens
    if current:
        packed.append(" ".join(current))
    return packed


def _overlap_tail(text: str, overlap_tokens: int) -> str:
    if overlap_tokens <= 0:
        return ""
    words = text.split()
    keep_words = max(1, int(overlap_tokens / 1.3))
    if len(words) <= keep_words:
        return text
    return " ".join(words[-keep_words:])


def chunk_segments(
    segments: Sequence[ExtractedSegment],
    *,
    chunk_size_tokens: int = 500,
    chunk_overlap_tokens: int = 80,
    max_chunks: int = 1500,
) -> list[DocumentChunkDraft]:
    """Pack extracted segments into overlapping chunks respecting provenance boundaries."""
    if chunk_size_tokens < 50:
        raise ValueError("chunk_size_tokens must be at least 50.")
    safe_overlap = max(0, min(chunk_overlap_tokens, chunk_size_tokens // 2))

    drafts: list[DocumentChunkDraft] = []
    buffer_text = ""
    buffer_page: int | None = None
    buffer_heading: str | None = None

    def emit(text: str, page: int | None, heading: str | None) -> None:
        cleaned = text.strip()
        if not cleaned:
            return
        if len(drafts) >= max_chunks:
            raise IngestionError(
                f"Document exceeds the maximum limit of {max_chunks} chunks.",
                code="CHUNK_LIMIT_EXCEEDED",
                retryable=False,
            )
        digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
        drafts.append(
            DocumentChunkDraft(
                chunk_index=len(drafts),
                content=cleaned,
                page_or_slide_number=page,
                heading_path=heading,
                token_count=estimate_tokens(cleaned),
                content_sha256=digest,
            )
        )

    for segment in segments:
        pieces = _split_oversized_text(segment.text, chunk_size_tokens)
        for piece in pieces:
            piece_tokens = estimate_tokens(piece)
            if not buffer_text:
                buffer_text = piece
                buffer_page = segment.page_or_slide_number
                buffer_heading = segment.heading_path
                continue

            same_context = (
                segment.page_or_slide_number == buffer_page
                and segment.heading_path == buffer_heading
            )
            combined = f"{buffer_text}\n\n{piece}"
            if same_context and estimate_tokens(combined) <= chunk_size_tokens:
                buffer_text = combined
                continue

            emit(buffer_text, buffer_page, buffer_heading)
            if same_context and safe_overlap > 0:
                tail = _overlap_tail(buffer_text, safe_overlap)
                candidate = f"{tail}\n\n{piece}" if tail else piece
                if estimate_tokens(candidate) <= chunk_size_tokens and piece_tokens < (
                    chunk_size_tokens
                ):
                    buffer_text = candidate
                else:
                    buffer_text = piece
            else:
                buffer_text = piece
            buffer_page = segment.page_or_slide_number
            buffer_heading = segment.heading_path

    if buffer_text:
        emit(buffer_text, buffer_page, buffer_heading)

    if not drafts:
        raise IngestionError(
            "Document produced zero indexable chunks.",
            code="EMPTY_DOCUMENT",
            retryable=False,
        )
    return drafts
