"""Pure-stdlib unit tests for bounded post-commit R2 deletion retries and orphan logging.

Runnable directly with ``python3 backend/tests/test_storage_deletion.py`` or via ``pytest``.
"""

from __future__ import annotations

import logging

from app.services.storage_deletion import delete_object_with_retry, hash_object_key


class _FakeLogger:
    def __init__(self) -> None:
        self.warnings: list[str] = []

    def warning(self, msg: str, *args: object) -> None:
        self.warnings.append(msg % args if args else msg)


class _PermanentR2Error(Exception):
    code = "R2_UNAVAILABLE"


class _UnconfiguredR2Error(Exception):
    code = "R2_UNCONFIGURED"


def test_transient_failure_recovers_with_backoff() -> None:
    calls = 0
    sleeps: list[float] = []
    fake_log = _FakeLogger()

    def flaky_delete(_key: str) -> bool:
        nonlocal calls
        calls += 1
        if calls < 2:
            raise _PermanentR2Error("temporary timeout")
        return True

    outcome = delete_object_with_retry(
        flaky_delete,
        object_key="workspaces/w1/docs/secret-name.pdf",
        workspace_id="w1",
        document_id="d1",
        request_id="req-1",
        max_attempts=3,
        base_delay_seconds=0.25,
        sleep_fn=sleeps.append,
        log=fake_log,  # type: ignore[arg-type]
    )
    assert outcome.deleted is True
    assert outcome.orphan_pending is False
    assert outcome.attempts == 2
    assert sleeps == [0.25]
    assert fake_log.warnings == []


def test_persistent_outage_emits_secret_free_orphan_alert() -> None:
    calls = 0
    sleeps: list[float] = []
    fake_log = _FakeLogger()
    raw_key = "workspaces/w1/docs/private-contract.pdf"

    def always_fail(_key: str) -> bool:
        nonlocal calls
        calls += 1
        raise _PermanentR2Error("network unreachable")

    outcome = delete_object_with_retry(
        always_fail,
        object_key=raw_key,
        workspace_id="ws-123",
        document_id="doc-456",
        request_id="req-789",
        max_attempts=3,
        base_delay_seconds=0.25,
        sleep_fn=sleeps.append,
        log=fake_log,  # type: ignore[arg-type]
    )
    assert outcome.deleted is False
    assert outcome.orphan_pending is True
    assert outcome.attempts == 3
    assert outcome.error_type == "_PermanentR2Error"
    assert sleeps == [0.25, 0.5]
    assert len(fake_log.warnings) == 1
    msg = fake_log.warnings[0]
    assert "event=r2.orphan_cleanup_pending" in msg
    assert hash_object_key(raw_key) in msg
    # Raw internal storage key must NOT leak into warning logs.
    assert raw_key not in msg


def test_non_retryable_error_stops_immediately() -> None:
    calls = 0
    fake_log = _FakeLogger()

    def unconfigured(_key: str) -> bool:
        nonlocal calls
        calls += 1
        raise _UnconfiguredR2Error("not configured")

    outcome = delete_object_with_retry(
        unconfigured,
        object_key="k",
        workspace_id="w",
        document_id="d",
        max_attempts=3,
        log=fake_log,  # type: ignore[arg-type]
    )
    assert calls == 1
    assert outcome.orphan_pending is True
    assert len(fake_log.warnings) == 1


def test_already_missing_is_idempotent_success() -> None:
    fake_log = _FakeLogger()
    outcome = delete_object_with_retry(
        lambda _key: False,
        object_key="missing-key",
        workspace_id="w",
        document_id="d",
        log=logging.getLogger("test"),
    )
    assert outcome.deleted is False
    assert outcome.already_missing is True
    assert outcome.orphan_pending is False
    assert outcome.attempts == 1
    assert fake_log.warnings == []


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"PASS {name}")
    print("ALL_STORAGE_DELETION_TESTS_OK")
