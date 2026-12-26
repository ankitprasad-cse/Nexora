"""Multi-layer document validation, filename sanitization, and streaming content inspection.

Defense-in-depth protections enforced server-side:
- Filename sanitization blocking path traversal, null bytes, control chars, and bidi overrides.
- Strict allowlist for PDF, DOCX, PPTX, TXT, and Markdown extensions and MIME types.
- Dual size enforcement (declaration + HEAD + actual streamed byte count).
- Full-object streaming SHA-256 checksum (never relying on headers or R2 ETag).
- Magic-byte, UTF-8 validity, OpenXML structure, and ZIP-bomb/executable entry inspection.
"""

from __future__ import annotations

import codecs
import hashlib
import re
import secrets
import tempfile
import uuid
import zipfile
from dataclasses import dataclass
from typing import Protocol

from app.core.exceptions import UnprocessableDocumentError
from app.models.enums import DocumentFormat

STREAM_CHUNK_BYTES = 64 * 1024  # 64 KiB
SPOOL_MEMORY_LIMIT_BYTES = 2 * 1024 * 1024  # 2 MiB before spilling ZIP checks to temp disk
MAX_FILENAME_LENGTH = 200
MAX_ZIP_ENTRIES = 2000
MAX_ZIP_UNCOMPRESSED_BYTES = 100 * 1024 * 1024  # 100 MiB total expanded cap
MAX_ZIP_COMPRESSION_RATIO = 100.0

EXTENSION_TO_FORMAT: dict[str, DocumentFormat] = {
    ".pdf": DocumentFormat.PDF,
    ".docx": DocumentFormat.DOCX,
    ".pptx": DocumentFormat.PPTX,
    ".txt": DocumentFormat.TXT,
    ".md": DocumentFormat.MD,
}

CANONICAL_MIME_BY_FORMAT: dict[DocumentFormat, str] = {
    DocumentFormat.PDF: "application/pdf",
    DocumentFormat.DOCX: (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    ),
    DocumentFormat.PPTX: (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation"
    ),
    DocumentFormat.TXT: "text/plain",
    DocumentFormat.MD: "text/markdown",
}

ALLOWED_MIMES_BY_FORMAT: dict[DocumentFormat, frozenset[str]] = {
    DocumentFormat.PDF: frozenset({"application/pdf"}),
    DocumentFormat.DOCX: frozenset(
        {"application/vnd.openxmlformats-officedocument.wordprocessingml.document"}
    ),
    DocumentFormat.PPTX: frozenset(
        {"application/vnd.openxmlformats-officedocument.presentationml.presentation"}
    ),
    DocumentFormat.TXT: frozenset({"text/plain"}),
    DocumentFormat.MD: frozenset({"text/markdown", "text/x-markdown", "text/plain"}),
}

_REQUIRED_OOXML_ENTRIES: dict[DocumentFormat, tuple[str, ...]] = {
    DocumentFormat.DOCX: ("[Content_Types].xml", "word/document.xml"),
    DocumentFormat.PPTX: ("[Content_Types].xml", "ppt/presentation.xml"),
}

_DANGEROUS_ZIP_EXTENSIONS = frozenset(
    {
        ".exe",
        ".dll",
        ".bat",
        ".cmd",
        ".ps1",
        ".vbs",
        ".js",
        ".jse",
        ".sh",
        ".scr",
        ".msi",
        ".jar",
        ".com",
        ".pif",
    }
)

_BINARY_MAGIC_PREFIXES: tuple[bytes, ...] = (
    b"MZ",  # Windows PE executable
    b"\x7fELF",  # Linux ELF executable
    b"\xca\xfe\xba\xbe",  # Mach-O / Java class
    b"%PDF-",
    b"PK\x03\x04",
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"GIF8",
)

_CONTROL_AND_BIDI_RE = re.compile(r"[\x00-\x1f\x7f\u200e\u200f\u202a-\u202e\u2066-\u2069]")


class ReadableStream(Protocol):
    """Minimal byte-stream interface satisfied by botocore StreamingBody and BytesIO."""

    def read(self, amt: int | None = None) -> bytes: ...


@dataclass(frozen=True)
class ValidatedDeclaration:
    sanitized_filename: str
    doc_format: DocumentFormat
    canonical_mime_type: str
    size_bytes: int


@dataclass(frozen=True)
class VerifiedFileResult:
    size_bytes: int
    sha256_checksum: str


def sanitize_filename(raw_filename: str) -> str:
    """Strip directory paths, traversal patterns, control chars, and bidi overrides."""
    if not raw_filename or "\x00" in raw_filename:
        raise UnprocessableDocumentError("Filename is invalid or contains unsafe characters.")

    # Strip both POSIX and Windows directory components unconditionally.
    base = raw_filename.replace("\\", "/").rsplit("/", 1)[-1]
    base = _CONTROL_AND_BIDI_RE.sub("", base).strip()
    if base in {"", ".", ".."}:
        raise UnprocessableDocumentError("Filename cannot be empty or a path reference.")

    # Prevent hidden dotfiles or trailing dots/spaces (Windows compatibility).
    base = base.lstrip(".").rstrip(". ")
    if not base or "." not in base:
        raise UnprocessableDocumentError("Filename must include a supported file extension.")

    if len(base) > MAX_FILENAME_LENGTH:
        stem, dot, ext = base.rpartition(".")
        keep = MAX_FILENAME_LENGTH - len(ext) - 1
        if keep < 1:
            raise UnprocessableDocumentError("Filename is too long.")
        base = f"{stem[:keep]}{dot}{ext}"

    return base


def safe_download_filename(filename: str) -> str:
    """Produce an ASCII-safe quoted filename for Content-Disposition attachment headers."""
    cleaned = re.sub(r"[^A-Za-z0-9._\- ]+", "_", filename).strip().strip(".")
    return cleaned or "document"


def validate_upload_declaration(
    *,
    filename: str,
    content_type: str,
    size_bytes: int,
    max_upload_size_mb: int,
) -> ValidatedDeclaration:
    """Validate declared filename, extension, MIME type, and file size before signing."""
    sanitized = sanitize_filename(filename)
    _, dot, raw_ext = sanitized.rpartition(".")
    ext = f"{dot}{raw_ext.lower()}" if dot else ""
    doc_format = EXTENSION_TO_FORMAT.get(ext)
    if doc_format is None:
        raise UnprocessableDocumentError(
            "Unsupported file type. Allowed formats: PDF, DOCX, PPTX, TXT, and Markdown.",
            code="UNSUPPORTED_FILE_TYPE",
        )

    normalized_mime = content_type.split(";", 1)[0].strip().lower()
    allowed_mimes = ALLOWED_MIMES_BY_FORMAT[doc_format]
    if normalized_mime not in allowed_mimes:
        raise UnprocessableDocumentError(
            f"Declared MIME type '{normalized_mime}' does not match '{ext}' files.",
            code="MIME_TYPE_MISMATCH",
        )

    max_bytes = max_upload_size_mb * 1024 * 1024
    if size_bytes <= 0:
        raise UnprocessableDocumentError("File cannot be empty.", code="FILE_EMPTY")
    if size_bytes > max_bytes:
        raise UnprocessableDocumentError(
            f"File exceeds the maximum allowed size of {max_upload_size_mb} MB.",
            code="FILE_TOO_LARGE",
        )

    return ValidatedDeclaration(
        sanitized_filename=sanitized,
        doc_format=doc_format,
        canonical_mime_type=CANONICAL_MIME_BY_FORMAT[doc_format],
        size_bytes=size_bytes,
    )


def generate_r2_object_key(
    *,
    workspace_id: uuid.UUID,
    document_id: uuid.UUID,
    doc_format: DocumentFormat,
) -> str:
    """Generate an opaque, server-owned R2 key never derived from user-supplied filenames."""
    nonce = secrets.token_hex(16)
    return f"workspaces/{workspace_id}/documents/{document_id}/{nonce}.{doc_format.value}"


def inspect_streamed_object(
    stream: ReadableStream,
    *,
    expected_format: DocumentFormat,
    max_bytes: int,
) -> VerifiedFileResult:
    """Stream an uploaded object to enforce size, compute full SHA-256, and verify content."""
    if expected_format in {DocumentFormat.DOCX, DocumentFormat.PPTX}:
        return _inspect_ooxml_stream(stream, expected_format=expected_format, max_bytes=max_bytes)
    if expected_format == DocumentFormat.PDF:
        return _inspect_pdf_stream(stream, max_bytes=max_bytes)
    return _inspect_text_stream(stream, max_bytes=max_bytes)


def _inspect_pdf_stream(stream: ReadableStream, *, max_bytes: int) -> VerifiedFileResult:
    hasher = hashlib.sha256()
    total = 0
    prefix = bytearray()

    while True:
        chunk = stream.read(STREAM_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise UnprocessableDocumentError(
                "Uploaded object exceeds the maximum allowed file size.",
                code="FILE_TOO_LARGE",
            )
        hasher.update(chunk)
        if len(prefix) < 1024:
            prefix.extend(chunk[: 1024 - len(prefix)])

    if total == 0:
        raise UnprocessableDocumentError("Uploaded file is empty.", code="FILE_EMPTY")
    if prefix.startswith((b"MZ", b"\x7fELF")) or b"%PDF-" not in bytes(prefix):
        raise UnprocessableDocumentError(
            "File contents do not match a valid PDF signature.",
            code="INVALID_FILE_SIGNATURE",
        )
    return VerifiedFileResult(size_bytes=total, sha256_checksum=hasher.hexdigest())


def _inspect_text_stream(stream: ReadableStream, *, max_bytes: int) -> VerifiedFileResult:
    hasher = hashlib.sha256()
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    total = 0
    prefix = bytearray()

    while True:
        chunk = stream.read(STREAM_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise UnprocessableDocumentError(
                "Uploaded object exceeds the maximum allowed file size.",
                code="FILE_TOO_LARGE",
            )
        if b"\x00" in chunk:
            raise UnprocessableDocumentError(
                "Text or Markdown file contains disallowed binary null bytes.",
                code="INVALID_FILE_SIGNATURE",
            )
        hasher.update(chunk)
        if len(prefix) < 16:
            prefix.extend(chunk[: 16 - len(prefix)])
        try:
            decoder.decode(chunk, final=False)
        except UnicodeDecodeError as exc:
            raise UnprocessableDocumentError(
                "Text or Markdown file must be valid UTF-8.",
                code="INVALID_ENCODING",
            ) from exc

    if total == 0:
        raise UnprocessableDocumentError("Uploaded file is empty.", code="FILE_EMPTY")
    try:
        decoder.decode(b"", final=True)
    except UnicodeDecodeError as exc:
        raise UnprocessableDocumentError(
            "Text or Markdown file must be valid UTF-8.",
            code="INVALID_ENCODING",
        ) from exc

    head = bytes(prefix)
    if any(head.startswith(magic) for magic in _BINARY_MAGIC_PREFIXES):
        raise UnprocessableDocumentError(
            "Binary file signature detected inside a TXT/Markdown upload.",
            code="INVALID_FILE_SIGNATURE",
        )
    return VerifiedFileResult(size_bytes=total, sha256_checksum=hasher.hexdigest())


def _inspect_ooxml_stream(
    stream: ReadableStream,
    *,
    expected_format: DocumentFormat,
    max_bytes: int,
) -> VerifiedFileResult:
    hasher = hashlib.sha256()
    total = 0
    prefix = bytearray()

    with tempfile.SpooledTemporaryFile(max_size=SPOOL_MEMORY_LIMIT_BYTES, mode="w+b") as spool:
        while True:
            chunk = stream.read(STREAM_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise UnprocessableDocumentError(
                    "Uploaded object exceeds the maximum allowed file size.",
                    code="FILE_TOO_LARGE",
                )
            hasher.update(chunk)
            if len(prefix) < 4:
                prefix.extend(chunk[: 4 - len(prefix)])
            spool.write(chunk)

        if total == 0:
            raise UnprocessableDocumentError("Uploaded file is empty.", code="FILE_EMPTY")
        if bytes(prefix) != b"PK\x03\x04":
            raise UnprocessableDocumentError(
                f"File contents do not match a valid {expected_format.value.upper()} archive.",
                code="INVALID_FILE_SIGNATURE",
            )

        spool.seek(0)
        _validate_ooxml_zip(spool, expected_format=expected_format)

    return VerifiedFileResult(size_bytes=total, sha256_checksum=hasher.hexdigest())


def _validate_ooxml_zip(spool: object, *, expected_format: DocumentFormat) -> None:
    try:
        zf = zipfile.ZipFile(spool, mode="r")  # type: ignore[arg-type]
    except zipfile.BadZipFile as exc:
        raise UnprocessableDocumentError(
            f"Uploaded {expected_format.value.upper()} file is corrupted or not a valid archive.",
            code="INVALID_ARCHIVE",
        ) from exc

    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise UnprocessableDocumentError(
                "Archive contains too many embedded entries.",
                code="ARCHIVE_LIMIT_EXCEEDED",
            )

        names: set[str] = set()
        total_uncompressed = 0
        for info in infos:
            entry_name = info.filename
            if entry_name.startswith("/") or "\\" in entry_name or ".." in entry_name.split("/"):
                raise UnprocessableDocumentError(
                    "Archive contains unsafe path traversal entries.",
                    code="UNSAFE_ARCHIVE_ENTRY",
                )
            if info.flag_bits & 0x1:
                raise UnprocessableDocumentError(
                    "Encrypted Office documents are not supported.",
                    code="ENCRYPTED_ARCHIVE",
                )
            lower_name = entry_name.lower()
            if any(lower_name.endswith(bad_ext) for bad_ext in _DANGEROUS_ZIP_EXTENSIONS):
                raise UnprocessableDocumentError(
                    "Archive contains a disallowed executable or script entry.",
                    code="UNSAFE_ARCHIVE_ENTRY",
                )
            total_uncompressed += info.file_size
            if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
                raise UnprocessableDocumentError(
                    "Archive expands beyond the safe maximum size.",
                    code="ZIP_BOMB_DETECTED",
                )
            if info.compress_size > 0:
                ratio = info.file_size / info.compress_size
                if ratio > MAX_ZIP_COMPRESSION_RATIO and info.file_size > 1024 * 1024:
                    raise UnprocessableDocumentError(
                        "Archive compression ratio exceeds safe limits.",
                        code="ZIP_BOMB_DETECTED",
                    )
            names.add(entry_name)

        required = _REQUIRED_OOXML_ENTRIES[expected_format]
        missing = [req for req in required if req not in names]
        if missing:
            raise UnprocessableDocumentError(
                f"Archive is missing required {expected_format.value.upper()} document structure.",
                code="INVALID_FILE_SIGNATURE",
            )
