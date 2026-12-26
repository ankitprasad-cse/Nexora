"""Unit tests for Phase 8 text extraction, normalization, and structure-aware chunking."""

from __future__ import annotations

import hashlib

import pytest

from app.models.enums import DocumentFormat
from app.services.chunker import chunk_segments, estimate_tokens
from app.services.document_parser import (
    ExtractedSegment,
    IngestionError,
    normalize_text,
    parse_document_bytes,
)


def test_normalize_text_strips_control_and_bidi_chars() -> None:
    raw = "Hello\r\n\r\n\r\n\x00World\u202e!\t  Line\x07 2"
    cleaned = normalize_text(raw)
    assert "\x00" not in cleaned
    assert "\u202e" not in cleaned
    assert "\x07" not in cleaned
    assert "\r" not in cleaned
    assert "\n\n\n" not in cleaned
    assert "Hello" in cleaned and "World!" in cleaned


def test_parse_txt_preserves_paragraphs_and_rejects_empty_or_invalid_utf8() -> None:
    doc = parse_document_bytes(
        b"First paragraph.\n\nSecond paragraph.\n",
        DocumentFormat.TXT,
    )
    assert len(doc.segments) == 2
    assert doc.segments[0].text == "First paragraph."
    assert doc.segments[1].text == "Second paragraph."

    with pytest.raises(IngestionError) as empty_exc:
        parse_document_bytes(b"   \n\n  ", DocumentFormat.TXT)
    assert empty_exc.value.code == "EMPTY_DOCUMENT"
    assert empty_exc.value.retryable is False

    with pytest.raises(IngestionError) as enc_exc:
        parse_document_bytes(b"\xff\xfe\xfd", DocumentFormat.TXT)
    assert enc_exc.value.code == "INVALID_ENCODING"


def test_parse_markdown_preserves_heading_paths_and_neutralizes_scripts() -> None:
    md = (
        b"# Architecture\n\n"
        b"Intro with <script>alert('xss')</script>safe text.\n\n"
        b"## Storage\n\n"
        b"Private <b>Cloudflare R2</b> bucket.\n\n"
        b"```python\n# not a heading inside code fence\nprint('ok')\n```\n"
    )
    doc = parse_document_bytes(md, DocumentFormat.MD)
    assert len(doc.segments) >= 2
    assert doc.segments[0].heading_path == "Architecture"
    assert "alert(" not in doc.segments[0].text
    assert "safe text" in doc.segments[0].text
    assert doc.segments[1].heading_path == "Architecture > Storage"
    assert "Cloudflare R2" in doc.segments[1].text


def test_parse_enforces_extracted_char_limit() -> None:
    big = b"word " * 500
    with pytest.raises(IngestionError) as exc_info:
        parse_document_bytes(big, DocumentFormat.TXT, max_extracted_chars=200)
    assert exc_info.value.code == "EXTRACTED_TEXT_TOO_LARGE"
    assert exc_info.value.retryable is False


def test_chunk_segments_respects_size_overlap_provenance_and_checksums() -> None:
    sentence = "Nexora indexes verified documents safely with provenance metadata."
    long_text = " ".join([sentence] * 35)
    segments = [
        ExtractedSegment(
            text=long_text,
            page_or_slide_number=3,
            heading_path="Guide > Security",
        ),
        ExtractedSegment(
            text="Slide four content.",
            page_or_slide_number=4,
            heading_path="Summary",
        ),
    ]
    drafts = chunk_segments(
        segments,
        chunk_size_tokens=120,
        chunk_overlap_tokens=20,
        max_chunks=50,
    )
    assert len(drafts) >= 3
    assert [d.chunk_index for d in drafts] == list(range(len(drafts)))
    for draft in drafts[:-1]:
        assert draft.page_or_slide_number == 3
        assert draft.heading_path == "Guide > Security"
        assert draft.content_sha256 == hashlib.sha256(draft.content.encode("utf-8")).hexdigest()
        assert draft.token_count == estimate_tokens(draft.content)

    # Separate page/heading never merges with previous chunk context.
    assert drafts[-1].page_or_slide_number == 4
    assert drafts[-1].heading_path == "Summary"
    assert drafts[-1].content == "Slide four content."


def test_chunk_segments_enforces_max_chunks_cap() -> None:
    segments = [
        ExtractedSegment(text=f"Paragraph {i} with distinct content.", page_or_slide_number=i)
        for i in range(1, 10)
    ]
    with pytest.raises(IngestionError) as exc_info:
        chunk_segments(segments, chunk_size_tokens=80, chunk_overlap_tokens=10, max_chunks=3)
    assert exc_info.value.code == "CHUNK_LIMIT_EXCEEDED"
