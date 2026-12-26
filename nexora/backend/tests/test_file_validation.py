"""Unit and security tests for multi-layer document validation and streaming inspection."""

from __future__ import annotations

import hashlib
import io
import uuid
import zipfile

import pytest

from app.core.exceptions import UnprocessableDocumentError
from app.models.enums import DocumentFormat
from app.services.file_validation import (
    generate_r2_object_key,
    inspect_streamed_object,
    safe_download_filename,
    sanitize_filename,
    validate_upload_declaration,
)


def _build_zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _valid_docx_bytes(extra: dict[str, bytes] | None = None) -> bytes:
    entries = {
        "[Content_Types].xml": b"<Types/>",
        "word/document.xml": b"<document>Hello Nexora</document>",
    }
    if extra:
        entries.update(extra)
    return _build_zip(entries)


def _valid_pptx_bytes() -> bytes:
    return _build_zip(
        {
            "[Content_Types].xml": b"<Types/>",
            "ppt/presentation.xml": b"<presentation/>",
        }
    )


def test_sanitize_filename_blocks_traversal_and_control_chars() -> None:
    assert sanitize_filename("../../etc/passwd.pdf") == "passwd.pdf"
    assert sanitize_filename(r"C:\Users\alice\..\..\secret.docx") == "secret.docx"
    assert sanitize_filename("report\u202eexe.pdf") == "reportexe.pdf"

    with pytest.raises(UnprocessableDocumentError):
        sanitize_filename("evil\x00.pdf")
    with pytest.raises(UnprocessableDocumentError):
        sanitize_filename("..")
    with pytest.raises(UnprocessableDocumentError):
        sanitize_filename("no_extension")


def test_safe_download_filename_neutralizes_header_injection() -> None:
    cleaned = safe_download_filename('report"\r\nX-Injected: 1.pdf')
    assert "\r" not in cleaned
    assert "\n" not in cleaned
    assert '"' not in cleaned


def test_validate_upload_declaration_accepts_all_five_formats() -> None:
    cases = [
        ("notes.pdf", "application/pdf", DocumentFormat.PDF),
        (
            "spec.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            DocumentFormat.DOCX,
        ),
        (
            "slides.pptx",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            DocumentFormat.PPTX,
        ),
        ("readme.txt", "text/plain; charset=utf-8", DocumentFormat.TXT),
        ("guide.md", "text/markdown", DocumentFormat.MD),
        ("alt.md", "text/plain", DocumentFormat.MD),
    ]
    for filename, mime, expected_format in cases:
        result = validate_upload_declaration(
            filename=filename,
            content_type=mime,
            size_bytes=1024,
            max_upload_size_mb=25,
        )
        assert result.doc_format == expected_format
        assert result.size_bytes == 1024


def test_validate_upload_declaration_rejects_bad_type_mime_and_size() -> None:
    with pytest.raises(UnprocessableDocumentError, match="Unsupported file type"):
        validate_upload_declaration(
            filename="payload.exe",
            content_type="application/octet-stream",
            size_bytes=512,
            max_upload_size_mb=25,
        )
    with pytest.raises(UnprocessableDocumentError, match="MIME type"):
        validate_upload_declaration(
            filename="report.pdf",
            content_type="text/plain",
            size_bytes=512,
            max_upload_size_mb=25,
        )
    with pytest.raises(UnprocessableDocumentError, match="empty"):
        validate_upload_declaration(
            filename="report.pdf",
            content_type="application/pdf",
            size_bytes=0,
            max_upload_size_mb=25,
        )
    with pytest.raises(UnprocessableDocumentError, match="maximum allowed size"):
        validate_upload_declaration(
            filename="report.pdf",
            content_type="application/pdf",
            size_bytes=26 * 1024 * 1024,
            max_upload_size_mb=25,
        )


def test_generate_r2_object_key_is_opaque_and_workspace_prefixed() -> None:
    ws_id = uuid.uuid4()
    doc_id = uuid.uuid4()
    k1 = generate_r2_object_key(
        workspace_id=ws_id,
        document_id=doc_id,
        doc_format=DocumentFormat.PDF,
    )
    k2 = generate_r2_object_key(
        workspace_id=ws_id,
        document_id=doc_id,
        doc_format=DocumentFormat.PDF,
    )
    assert k1 != k2
    assert k1.startswith(f"workspaces/{ws_id}/documents/{doc_id}/")
    assert k1.endswith(".pdf")


def test_inspect_streamed_object_verifies_full_sha256_for_all_valid_formats() -> None:
    # Make PDF larger than a single 64 KiB read chunk so full-stream hashing is exercised.
    pdf_bytes = b"%PDF-1.7\n" + (b"A" * (140 * 1024)) + b"\n%%EOF"
    docx_bytes = _valid_docx_bytes()
    pptx_bytes = _valid_pptx_bytes()
    txt_bytes = "Hello Nexora!\nLine 2 with UTF-8: café\n".encode()
    md_bytes = b"# Heading\n\n- bullet item\n"

    for fmt, payload in [
        (DocumentFormat.PDF, pdf_bytes),
        (DocumentFormat.DOCX, docx_bytes),
        (DocumentFormat.PPTX, pptx_bytes),
        (DocumentFormat.TXT, txt_bytes),
        (DocumentFormat.MD, md_bytes),
    ]:
        verified = inspect_streamed_object(
            io.BytesIO(payload),
            expected_format=fmt,
            max_bytes=5 * 1024 * 1024,
        )
        assert verified.size_bytes == len(payload)
        assert verified.sha256_checksum == hashlib.sha256(payload).hexdigest()


def test_inspect_streamed_object_rejects_disguised_executables_and_invalid_utf8() -> None:
    with pytest.raises(UnprocessableDocumentError, match="PDF"):
        inspect_streamed_object(
            io.BytesIO(b"MZ\x90\x00fake executable disguised as pdf"),
            expected_format=DocumentFormat.PDF,
            max_bytes=1024 * 1024,
        )
    with pytest.raises(UnprocessableDocumentError, match="null bytes"):
        inspect_streamed_object(
            io.BytesIO(b"hello\x00world"),
            expected_format=DocumentFormat.TXT,
            max_bytes=1024 * 1024,
        )
    with pytest.raises(UnprocessableDocumentError, match="Binary file signature"):
        inspect_streamed_object(
            io.BytesIO(b"%PDF-1.4\nnot markdown"),
            expected_format=DocumentFormat.MD,
            max_bytes=1024 * 1024,
        )
    with pytest.raises(UnprocessableDocumentError, match="UTF-8"):
        inspect_streamed_object(
            io.BytesIO(b"\xff\xfe\xfd"),
            expected_format=DocumentFormat.TXT,
            max_bytes=1024 * 1024,
        )


def test_inspect_ooxml_blocks_traversal_scripts_corrupt_and_zip_bombs() -> None:
    corrupt = b"PK\x03\x04not-a-real-zip"
    with pytest.raises(UnprocessableDocumentError, match="corrupted"):
        inspect_streamed_object(
            io.BytesIO(corrupt),
            expected_format=DocumentFormat.DOCX,
            max_bytes=1024 * 1024,
        )

    traversal = _valid_docx_bytes({"../evil.xml": b"<x/>"})
    with pytest.raises(UnprocessableDocumentError, match="traversal"):
        inspect_streamed_object(
            io.BytesIO(traversal),
            expected_format=DocumentFormat.DOCX,
            max_bytes=1024 * 1024,
        )

    executable = _valid_docx_bytes({"word/media/dropper.ps1": b"Write-Host bad"})
    with pytest.raises(UnprocessableDocumentError, match="executable"):
        inspect_streamed_object(
            io.BytesIO(executable),
            expected_format=DocumentFormat.DOCX,
            max_bytes=1024 * 1024,
        )

    # High compression ratio (>100x with >1 MiB expanded) triggers ZIP-bomb rejection.
    bomb = _valid_docx_bytes({"word/huge.xml": b"0" * (2 * 1024 * 1024)})
    with pytest.raises(UnprocessableDocumentError, match="compression ratio"):
        inspect_streamed_object(
            io.BytesIO(bomb),
            expected_format=DocumentFormat.DOCX,
            max_bytes=10 * 1024 * 1024,
        )

    missing_part = _build_zip({"[Content_Types].xml": b"<Types/>"})
    with pytest.raises(UnprocessableDocumentError, match="missing required"):
        inspect_streamed_object(
            io.BytesIO(missing_part),
            expected_format=DocumentFormat.DOCX,
            max_bytes=1024 * 1024,
        )
