"""Pure-stdlib unit tests for incremental streaming webhook body-limit enforcement.

Runnable directly with ``python3 backend/tests/test_webhook_body_limit.py`` or via ``pytest``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from app.core.webhook_body import BodyLimitError, read_body_with_limit


class CountingStream:
    """Tracks how many chunks were pulled to prove early abort before buffering."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.consumed = 0

    def stream(self) -> AsyncIterator[bytes]:
        async def _gen() -> AsyncIterator[bytes]:
            for chunk in self._chunks:
                self.consumed += 1
                yield chunk

        return _gen()


def _run(coro):
    return asyncio.run(coro)


def _expect_error(coro, *, expected_status: int, expected_code: str) -> None:
    try:
        _run(coro)
    except BodyLimitError as exc:
        assert exc.status_code == expected_status, (
            f"Expected {expected_status}, got {exc.status_code}"
        )
        assert exc.code == expected_code, f"Expected {expected_code}, got {exc.code}"
        return
    raise AssertionError(f"Expected BodyLimitError({expected_status}, {expected_code})")


def test_valid_payload_within_limit() -> None:
    src = CountingStream([b'{"type":', b'"user.created"}'])
    body = _run(read_body_with_limit(src.stream(), headers={"Content-Length": "23"}, max_bytes=64))
    assert body == b'{"type":"user.created"}'
    assert src.consumed == 2


def test_exact_boundary_and_plus_one() -> None:
    ok_src = CountingStream([b"a" * 16, b"b" * 16])
    body = _run(read_body_with_limit(ok_src.stream(), headers={}, max_bytes=32))
    assert len(body) == 32

    over_src = CountingStream([b"a" * 16, b"b" * 17, b"never_read"])
    _expect_error(
        read_body_with_limit(over_src.stream(), headers={}, max_bytes=32),
        expected_status=413,
        expected_code="PAYLOAD_TOO_LARGE",
    )
    assert over_src.consumed == 2


def test_oversized_content_length_rejected_without_reading_stream() -> None:
    src = CountingStream([b"should_never_be_consumed"])
    _expect_error(
        read_body_with_limit(src.stream(), headers={"Content-Length": "999"}, max_bytes=64),
        expected_status=413,
        expected_code="PAYLOAD_TOO_LARGE",
    )
    assert src.consumed == 0


def test_missing_content_length_aborts_mid_stream() -> None:
    src = CountingStream([b"x" * 20, b"y" * 20, b"z" * 20, b"trailing_ignored"])
    _expect_error(
        read_body_with_limit(src.stream(), headers={}, max_bytes=50),
        expected_status=413,
        expected_code="PAYLOAD_TOO_LARGE",
    )
    assert src.consumed == 3


def test_misleading_small_content_length_aborts_mid_stream() -> None:
    src = CountingStream([b"m" * 30, b"m" * 30, b"should_not_read"])
    _expect_error(
        read_body_with_limit(
            src.stream(),
            headers={"Content-Length": "10"},
            max_bytes=50,
        ),
        expected_status=413,
        expected_code="PAYLOAD_TOO_LARGE",
    )
    assert src.consumed == 2


def test_malformed_and_negative_content_length_rejected() -> None:
    for bad in ("abc", "-5", "12.5", ""):
        src = CountingStream([b"x"])
        _expect_error(
            read_body_with_limit(
                src.stream(),
                headers={"Content-Length": bad},
                max_bytes=50,
            ),
            expected_status=400,
            expected_code="INVALID_CONTENT_LENGTH",
        )
        assert src.consumed == 0


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"PASS {name}")
    print("ALL_WEBHOOK_BODY_LIMIT_TESTS_OK")
