"""Pure-stdlib bounded post-commit storage deletion helper with orphan logging.

Called ONLY AFTER the PostgreSQL transaction removing the document record has
committed (zero external network I/O while holding DB row locks; eliminates
R2-success / DB-failure irreversible blob loss).

If all bounded retry attempts fail due to persistent storage outage, emits a
secret-free structured warning (``event="r2.orphan_cleanup_pending"``) with a
SHA-256 hash of the object key so operators can reconcile safely without
exposing raw internal bucket paths in user-facing audit logs.
"""

from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

logger = logging.getLogger("nexora.storage.cleanup")


@dataclass(frozen=True)
class StorageDeletionOutcome:
    """Result of bounded post-commit R2 object deletion."""

    deleted: bool
    already_missing: bool
    orphan_pending: bool
    attempts: int
    error_type: str | None = None


def hash_object_key(object_key: str) -> str:
    """Return a non-reversible SHA-256 fingerprint for structured logs."""
    return hashlib.sha256(object_key.encode("utf-8")).hexdigest()


def delete_object_with_retry(
    delete_fn: Callable[[str], bool],
    *,
    object_key: str,
    workspace_id: str,
    document_id: str,
    request_id: str | None = None,
    max_attempts: int = 3,
    base_delay_seconds: float = 0.25,
    sleep_fn: Callable[[float], None] = time.sleep,
    non_retryable_codes: frozenset[str] = frozenset({"R2_UNCONFIGURED"}),
    log: logging.Logger | None = None,
) -> StorageDeletionOutcome:
    """Invoke ``delete_fn(object_key)`` with bounded retries and orphan alert logging.

    ``delete_fn`` contract:
    - Returns ``True`` when the object was deleted.
    - Returns ``False`` when the object was already missing (404 / NoSuchKey).
    - Raises on transient or permanent errors (errors carrying ``code`` in
      ``non_retryable_codes`` stop immediately without further retries).
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")
    target_logger = log or logger
    last_error_type: str | None = None

    for attempt in range(1, max_attempts + 1):
        try:
            removed = delete_fn(object_key)
            if removed:
                return StorageDeletionOutcome(
                    deleted=True,
                    already_missing=False,
                    orphan_pending=False,
                    attempts=attempt,
                )
            return StorageDeletionOutcome(
                deleted=False,
                already_missing=True,
                orphan_pending=False,
                attempts=attempt,
            )
        except Exception as exc:
            last_error_type = type(exc).__name__
            err_code = getattr(exc, "code", None)
            if err_code in non_retryable_codes or attempt >= max_attempts:
                break
            delay = min(5.0, base_delay_seconds * (2 ** (attempt - 1)))
            sleep_fn(delay)

    key_hash = hash_object_key(object_key)
    target_logger.warning(
        "event=r2.orphan_cleanup_pending workspace_id=%s document_id=%s "
        "object_key_sha256=%s attempts=%s error_type=%s request_id=%s",
        workspace_id,
        document_id,
        key_hash,
        attempt,
        last_error_type or "UnknownError",
        request_id or "-",
    )
    return StorageDeletionOutcome(
        deleted=False,
        already_missing=False,
        orphan_pending=True,
        attempts=attempt,
        error_type=last_error_type,
    )
