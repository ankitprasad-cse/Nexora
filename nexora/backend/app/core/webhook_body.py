"""Incremental streaming body-size enforcement for untrusted webhook requests.

Never relies solely on ``Content-Length`` (which may be omitted, malformed, or
spoofed smaller than the actual streamed payload). Checks cumulative byte size
BEFORE appending each chunk and stops iterating immediately upon overflow.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping


class BodyLimitError(Exception):
    """Raised when a streamed request body violates size or header constraints."""

    def __init__(self, *, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def parse_content_length_header(
    headers: Mapping[str, str],
    *,
    max_bytes: int,
) -> int | None:
    """Validate optional ``Content-Length`` as a fast-reject guard (never sole check)."""
    matches = [val for key, val in headers.items() if key.lower() == "content-length"]
    if not matches:
        return None
    normalized = [value.strip() for value in matches]
    # Reject duplicate conflicting Content-Length values.
    if len(set(normalized)) > 1:
        raise BodyLimitError(
            status_code=400,
            code="INVALID_CONTENT_LENGTH",
            message="Conflicting Content-Length headers are not permitted.",
        )
    raw = normalized[0]
    if not raw or not raw.isdigit():
        raise BodyLimitError(
            status_code=400,
            code="INVALID_CONTENT_LENGTH",
            message="Content-Length header must be a non-negative integer.",
        )
    length = int(raw, 10)
    if length > max_bytes:
        raise BodyLimitError(
            status_code=413,
            code="PAYLOAD_TOO_LARGE",
            message=f"Webhook payload exceeds maximum allowed size of {max_bytes} bytes.",
        )
    return length


async def read_body_with_limit(
    chunks: AsyncIterator[bytes],
    *,
    headers: Mapping[str, str],
    max_bytes: int,
) -> bytes:
    """Read an async byte stream incrementally, aborting immediately above ``max_bytes``."""
    if max_bytes < 1:
        raise ValueError("max_bytes must be >= 1")

    parse_content_length_header(headers, max_bytes=max_bytes)

    buffer = bytearray()
    total_bytes = 0
    async for chunk in chunks:
        if not chunk:
            continue
        if total_bytes + len(chunk) > max_bytes:
            raise BodyLimitError(
                status_code=413,
                code="PAYLOAD_TOO_LARGE",
                message=f"Webhook payload exceeds maximum allowed size of {max_bytes} bytes.",
            )
        buffer.extend(chunk)
        total_bytes += len(chunk)

    return bytes(buffer)
