"""Secure, bounded text extraction and normalization for PDF, DOCX, PPTX, TXT, and Markdown.

Extracted document content is always treated as untrusted data:
- Control characters, null bytes, and bidi overrides are stripped.
- HTML/script blocks in Markdown are neutralized using stdlib parsing (never executed).
- Hard page, slide, and character caps defend against parser denial-of-service.
- Mixed/scanned PDFs index available text and record non-fatal warnings for skipped
  image-only pages; documents with zero extractable text fail honestly.
"""

from __future__ import annotations

import io
import re
import unicodedata
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any

from app.models.enums import DocumentFormat

_CONTROL_AND_BIDI_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200e\u200f\u202a-\u202e\u2066-\u2069]"
)
_SCRIPT_STYLE_BLOCK_RE = re.compile(
    r"<(script|style)\b[^>]*>.*?</\1>",
    re.IGNORECASE | re.DOTALL,
)
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_DOCX_HEADING_RE = re.compile(r"^heading\s+([1-6])$", re.IGNORECASE)


class IngestionError(Exception):
    """Domain error distinguishing retryable transient failures from permanent ones."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "INGESTION_FAILED",
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.retryable = retryable


@dataclass(frozen=True)
class ExtractedSegment:
    """Normalized text block preserving source page/slide number and heading hierarchy."""

    text: str
    page_or_slide_number: int | None = None
    heading_path: str | None = None


@dataclass(frozen=True)
class ExtractedDocument:
    """Structured output returned by format-specific extractors."""

    segments: list[ExtractedSegment]
    warnings: list[str] = field(default_factory=list)
    total_chars: int = 0


class _SafeTextHTMLStripper(HTMLParser):
    """Strip HTML tags safely via stdlib HTMLParser without executing anything."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self._parts.append(data)

    def get_text(self) -> str:
        return "".join(self._parts)


def normalize_text(raw: str) -> str:
    """Normalize line endings, strip unsafe control/bidi chars, and collapse excess noise."""
    if not raw:
        return ""
    cleaned = unicodedata.normalize("NFC", raw)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _CONTROL_AND_BIDI_RE.sub("", cleaned)
    cleaned = cleaned.replace("\t", " ")
    lines = [_MULTI_SPACE_RE.sub(" ", line).strip() for line in cleaned.split("\n")]
    joined = "\n".join(lines)
    joined = _MULTI_NEWLINE_RE.sub("\n\n", joined)
    return joined.strip()


def _format_heading_path(stack: list[tuple[int, str]]) -> str | None:
    if not stack:
        return None
    joined = " > ".join(title for _, title in stack if title)
    return joined[:500] or None


def _push_heading(stack: list[tuple[int, str]], level: int, title: str) -> list[tuple[int, str]]:
    clean_title = normalize_text(title)
    if not clean_title:
        return stack
    kept = [(lvl, text) for lvl, text in stack if lvl < level]
    kept.append((level, clean_title[:160]))
    return kept


def _strip_html_safely(raw_md: str) -> str:
    without_scripts = _SCRIPT_STYLE_BLOCK_RE.sub(" ", raw_md)
    if "<" not in without_scripts:
        return without_scripts
    stripper = _SafeTextHTMLStripper()
    try:
        stripper.feed(without_scripts)
        stripper.close()
        return stripper.get_text()
    except Exception:
        return re.sub(r"<[^>]+>", " ", without_scripts)


def _enforce_char_limit(total_chars: int, limit: int) -> None:
    if total_chars > limit:
        raise IngestionError(
            f"Extracted text exceeds the safe limit of {limit:,} characters.",
            code="EXTRACTED_TEXT_TOO_LARGE",
            retryable=False,
        )


def _extract_txt(content: bytes, *, max_extracted_chars: int) -> ExtractedDocument:
    try:
        decoded = content.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise IngestionError(
            "Text file is not valid UTF-8.",
            code="INVALID_ENCODING",
            retryable=False,
        ) from exc

    normalized = normalize_text(decoded)
    _enforce_char_limit(len(normalized), max_extracted_chars)
    if not normalized:
        raise IngestionError(
            "Document contains no extractable text.",
            code="EMPTY_DOCUMENT",
            retryable=False,
        )

    paragraphs = [p.strip() for p in normalized.split("\n\n") if p.strip()]
    segments = [ExtractedSegment(text=p) for p in paragraphs]
    return ExtractedDocument(segments=segments, total_chars=sum(len(s.text) for s in segments))


def _extract_markdown(content: bytes, *, max_extracted_chars: int) -> ExtractedDocument:
    try:
        decoded = content.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise IngestionError(
            "Markdown file is not valid UTF-8.",
            code="INVALID_ENCODING",
            retryable=False,
        ) from exc

    decoded = decoded.replace("\r\n", "\n").replace("\r", "\n")
    _enforce_char_limit(len(decoded), max_extracted_chars)

    stack: list[tuple[int, str]] = []
    buffer: list[str] = []
    segments: list[ExtractedSegment] = []
    total_chars = 0
    in_code_fence = False

    def flush_buffer() -> None:
        nonlocal total_chars
        if not buffer:
            return
        raw_block = "\n".join(buffer)
        buffer.clear()
        cleaned = normalize_text(_strip_html_safely(raw_block))
        if not cleaned:
            return
        total_chars += len(cleaned)
        _enforce_char_limit(total_chars, max_extracted_chars)
        segments.append(
            ExtractedSegment(
                text=cleaned,
                heading_path=_format_heading_path(stack),
            )
        )

    for line in decoded.split("\n"):
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code_fence = not in_code_fence
            buffer.append(line)
            continue
        if not in_code_fence:
            match = _MD_HEADING_RE.match(line)
            if match:
                flush_buffer()
                level = len(match.group(1))
                heading_text = _strip_html_safely(match.group(2))
                stack = _push_heading(stack, level, heading_text)
                continue
            if not stripped:
                flush_buffer()
                continue
        buffer.append(line)

    flush_buffer()
    if not segments:
        raise IngestionError(
            "Markdown document contains no extractable text.",
            code="EMPTY_DOCUMENT",
            retryable=False,
        )
    return ExtractedDocument(segments=segments, total_chars=total_chars)


def _extract_pdf(
    content: bytes,
    *,
    max_pdf_pages: int,
    max_extracted_chars: int,
) -> ExtractedDocument:
    try:
        import fitz  # PyMuPDF
    except ImportError as exc:
        raise IngestionError(
            "PDF parser dependency (pymupdf) is not installed on the backend.",
            code="PARSER_UNAVAILABLE",
            retryable=False,
        ) from exc

    try:
        pdf = fitz.open(stream=content, filetype="pdf")
    except Exception as exc:
        raise IngestionError(
            "PDF file is corrupted or unreadable.",
            code="CORRUPT_DOCUMENT",
            retryable=False,
        ) from exc

    segments: list[ExtractedSegment] = []
    skipped_image_pages: list[int] = []
    total_chars = 0

    with pdf:
        if getattr(pdf, "is_encrypted", False):
            raise IngestionError(
                "Password-protected PDF files are not supported.",
                code="ENCRYPTED_DOCUMENT",
                retryable=False,
            )
        if pdf.page_count > max_pdf_pages:
            raise IngestionError(
                f"PDF exceeds the maximum supported limit of {max_pdf_pages} pages.",
                code="PAGE_LIMIT_EXCEEDED",
                retryable=False,
            )

        for idx in range(pdf.page_count):
            page_num = idx + 1
            page = pdf.load_page(idx)
            text = normalize_text(page.get_text("text") or "")
            if not text:
                if page.get_images(full=False) or page.get_drawings():
                    skipped_image_pages.append(page_num)
                continue

            total_chars += len(text)
            _enforce_char_limit(total_chars, max_extracted_chars)
            segments.append(ExtractedSegment(text=text, page_or_slide_number=page_num))

    if not segments:
        if skipped_image_pages:
            raise IngestionError(
                "No extractable text found (scanned/image-only PDF; OCR is not enabled).",
                code="OCR_NOT_SUPPORTED",
                retryable=False,
            )
        raise IngestionError(
            "PDF document contains no extractable text.",
            code="EMPTY_DOCUMENT",
            retryable=False,
        )

    warnings: list[str] = []
    if skipped_image_pages:
        sample = ", ".join(str(p) for p in skipped_image_pages[:10])
        suffix = "…" if len(skipped_image_pages) > 10 else ""
        warnings.append(
            f"{len(skipped_image_pages)} image-only page(s) skipped (page(s) {sample}{suffix}); "
            "OCR is not enabled."
        )

    return ExtractedDocument(segments=segments, warnings=warnings, total_chars=total_chars)


def _iter_docx_blocks(doc: Any) -> list[tuple[str, Any]]:
    """Yield paragraph and table objects in exact body order."""
    from docx.oxml.table import CT_Tbl
    from docx.oxml.text.paragraph import CT_P
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    blocks: list[tuple[str, Any]] = []
    for child in doc.element.body.iterchildren():
        if isinstance(child, CT_P):
            blocks.append(("p", Paragraph(child, doc)))
        elif isinstance(child, CT_Tbl):
            blocks.append(("t", Table(child, doc)))
    return blocks


def _extract_docx(content: bytes, *, max_extracted_chars: int) -> ExtractedDocument:
    try:
        from docx import Document as DocxDocument
    except ImportError as exc:
        raise IngestionError(
            "DOCX parser dependency (python-docx) is not installed on the backend.",
            code="PARSER_UNAVAILABLE",
            retryable=False,
        ) from exc

    try:
        doc = DocxDocument(io.BytesIO(content))
    except Exception as exc:
        raise IngestionError(
            "DOCX file is corrupted or unreadable.",
            code="CORRUPT_DOCUMENT",
            retryable=False,
        ) from exc

    stack: list[tuple[int, str]] = []
    segments: list[ExtractedSegment] = []
    total_chars = 0

    for kind, block in _iter_docx_blocks(doc):
        if kind == "p":
            style_name = str(block.style.name) if block.style and block.style.name else ""
            text = normalize_text(block.text or "")
            if not text:
                continue
            match = _DOCX_HEADING_RE.match(style_name.strip())
            if match:
                stack = _push_heading(stack, int(match.group(1)), text)
                continue
            total_chars += len(text)
            _enforce_char_limit(total_chars, max_extracted_chars)
            segments.append(ExtractedSegment(text=text, heading_path=_format_heading_path(stack)))
        else:
            row_lines: list[str] = []
            for row in block.rows:
                cells = [normalize_text(cell.text or "") for cell in row.cells]
                line = " | ".join(c for c in cells if c)
                if line:
                    row_lines.append(line)
            table_text = normalize_text("\n".join(row_lines))
            if not table_text:
                continue
            total_chars += len(table_text)
            _enforce_char_limit(total_chars, max_extracted_chars)
            segments.append(
                ExtractedSegment(text=table_text, heading_path=_format_heading_path(stack))
            )

    if not segments:
        raise IngestionError(
            "DOCX document contains no extractable text.",
            code="EMPTY_DOCUMENT",
            retryable=False,
        )
    return ExtractedDocument(segments=segments, total_chars=total_chars)


def _extract_pptx(
    content: bytes,
    *,
    max_pptx_slides: int,
    max_extracted_chars: int,
) -> ExtractedDocument:
    try:
        from pptx import Presentation
    except ImportError as exc:
        raise IngestionError(
            "PPTX parser dependency (python-pptx) is not installed on the backend.",
            code="PARSER_UNAVAILABLE",
            retryable=False,
        ) from exc

    try:
        prs = Presentation(io.BytesIO(content))
    except Exception as exc:
        raise IngestionError(
            "PPTX file is corrupted or unreadable.",
            code="CORRUPT_DOCUMENT",
            retryable=False,
        ) from exc

    slides = list(prs.slides)
    if len(slides) > max_pptx_slides:
        raise IngestionError(
            f"PPTX exceeds the maximum supported limit of {max_pptx_slides} slides.",
            code="SLIDE_LIMIT_EXCEEDED",
            retryable=False,
        )

    segments: list[ExtractedSegment] = []
    total_chars = 0

    for idx, slide in enumerate(slides, start=1):
        slide_title: str | None = None
        if slide.shapes.title and getattr(slide.shapes.title, "text", None):
            cleaned_title = normalize_text(slide.shapes.title.text)
            slide_title = cleaned_title[:160] or None

        parts: list[str] = []
        for shape in slide.shapes:
            if getattr(shape, "has_text_frame", False):
                txt = normalize_text(shape.text_frame.text or "")
                if txt and txt != slide_title:
                    parts.append(txt)
            elif getattr(shape, "has_table", False):
                for row in shape.table.rows:
                    cells = [normalize_text(cell.text or "") for cell in row.cells]
                    line = " | ".join(c for c in cells if c)
                    if line:
                        parts.append(line)

        if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
            notes = normalize_text(slide.notes_slide.notes_text_frame.text or "")
            if notes:
                parts.append(f"Speaker notes: {notes}")

        combined = normalize_text("\n\n".join(parts))
        if not combined and slide_title:
            combined = slide_title
        if not combined:
            continue

        total_chars += len(combined)
        _enforce_char_limit(total_chars, max_extracted_chars)
        segments.append(
            ExtractedSegment(
                text=combined,
                page_or_slide_number=idx,
                heading_path=slide_title,
            )
        )

    if not segments:
        raise IngestionError(
            "Presentation contains no extractable text.",
            code="EMPTY_DOCUMENT",
            retryable=False,
        )
    return ExtractedDocument(segments=segments, total_chars=total_chars)


def parse_document_bytes(
    content: bytes,
    doc_format: DocumentFormat,
    *,
    max_pdf_pages: int = 500,
    max_pptx_slides: int = 300,
    max_extracted_chars: int = 2_000_000,
) -> ExtractedDocument:
    """Dispatch document extraction based on the verified Phase 7 DocumentFormat."""
    if not content:
        raise IngestionError("Document content is empty.", code="EMPTY_DOCUMENT", retryable=False)
    if doc_format == DocumentFormat.PDF:
        return _extract_pdf(
            content,
            max_pdf_pages=max_pdf_pages,
            max_extracted_chars=max_extracted_chars,
        )
    if doc_format == DocumentFormat.DOCX:
        return _extract_docx(content, max_extracted_chars=max_extracted_chars)
    if doc_format == DocumentFormat.PPTX:
        return _extract_pptx(
            content,
            max_pptx_slides=max_pptx_slides,
            max_extracted_chars=max_extracted_chars,
        )
    if doc_format == DocumentFormat.MD:
        return _extract_markdown(content, max_extracted_chars=max_extracted_chars)
    return _extract_txt(content, max_extracted_chars=max_extracted_chars)
