"""Fenced durable Cloudflare R2 orphan-deletion outbox worker & lifespan sweeper."""

from __future__ import annotations

import asyncio
import inspect
import logging
import random
import re
import threading
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime

from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.db.session import get_session_factory, run_in_tracked_daemon_thread
from app.repositories.outbox import OutboxClaim, OutboxRepository
from app.services.r2_storage import R2StorageService

logger = logging.getLogger("nexora.storage.outbox")

_SAFE_ERROR_CODE_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_NON_RETRYABLE_ERROR_CODES = frozenset({"INVALID_OBJECT_KEY"})


def compute_retry_backoff_seconds(
    *,
    attempt: int,
    base_seconds: int = 15,
    max_seconds: int = 3600,
    jitter_fn: Callable[[float], float] | None = None,
) -> float:
    """Compute bounded exponential backoff with optional positive jitter."""
    if attempt < 1:
        raise ValueError("attempt must be >= 1.")
    safe_base = max(1, base_seconds)
    safe_max = max(safe_base, max_seconds)
    exp_delay = float(min(safe_max, safe_base * (2 ** (attempt - 1))))
    if jitter_fn is None:
        jitter = random.uniform(0.0, 0.25 * exp_delay)
    else:
        jitter = max(0.0, float(jitter_fn(exp_delay)))
    return min(float(safe_max), exp_delay + jitter)


def sanitize_error_code(exc: BaseException) -> str:
    """Extract a short, secret-free error code without raw storage response bodies."""
    raw = getattr(exc, "code", None)
    candidate = str(raw) if isinstance(raw, str) and raw.strip() else type(exc).__name__
    cleaned = _SAFE_ERROR_CODE_RE.sub("_", candidate).strip("_")
    return (cleaned or "UnknownError")[:64]


def _default_now() -> datetime:
    return datetime.now(UTC)


def execute_claimed_deletion(
    claim: OutboxClaim,
    *,
    delete_fn: Callable[[str], bool],
    outbox_repo_factory: Callable[[], tuple[Session, OutboxRepository]],
    backoff_base_seconds: int,
    backoff_max_seconds: int,
    clock: Callable[[], datetime] = _default_now,
    jitter_fn: Callable[[float], float] | None = None,
    log: logging.Logger | None = None,
) -> str:
    """Execute one already-claimed R2 deletion with ZERO DB locks held during network I/O.

    Returns one of: ``"completed"``, ``"already_missing"``, ``"retried"``,
    ``"failed_terminal"``, or ``"lease_lost"``.
    """
    target_log = log or logger
    try:
        removed = delete_fn(claim.object_key)
    except Exception as exc:
        err_code = sanitize_error_code(exc)
        retryable = err_code not in _NON_RETRYABLE_ERROR_CODES
        delay = compute_retry_backoff_seconds(
            attempt=claim.attempts + 1,
            base_seconds=backoff_base_seconds,
            max_seconds=backoff_max_seconds,
            jitter_fn=jitter_fn,
        )
        session, repo = outbox_repo_factory()
        try:
            outcome = repo.mark_failure_fenced(
                claim,
                error_code=err_code,
                retryable=retryable,
                retry_delay_seconds=delay,
                now=clock(),
            )
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

        if outcome is None:
            target_log.warning(
                "event=r2.outbox.lease_lost id=%s object_key_sha256=%s gen=%s",
                claim.id,
                claim.object_key_sha256,
                claim.lease_generation,
            )
            return "lease_lost"

        if outcome == "failed_terminal":
            target_log.error(
                "event=r2.outbox.failed_terminal id=%s object_key_sha256=%s "
                "attempts=%s error_code=%s",
                claim.id,
                claim.object_key_sha256,
                claim.attempts + 1,
                err_code,
            )
            return "failed_terminal"

        target_log.warning(
            "event=r2.outbox.retry_scheduled id=%s object_key_sha256=%s "
            "attempts=%s delay_s=%.2f error_code=%s",
            claim.id,
            claim.object_key_sha256,
            claim.attempts + 1,
            delay,
            err_code,
        )
        return "retried"

    session, repo = outbox_repo_factory()
    try:
        updated = repo.mark_completed_fenced(claim, now=clock())
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

    if not updated:
        target_log.warning(
            "event=r2.outbox.lease_lost id=%s object_key_sha256=%s gen=%s",
            claim.id,
            claim.object_key_sha256,
            claim.lease_generation,
        )
        return "lease_lost"

    return "completed" if removed else "already_missing"


class OutboxWorker:
    """Multi-instance-safe worker draining ``pending_storage_deletions``."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        settings: Settings,
        delete_fn: Callable[[str], bool] | None = None,
        clock: Callable[[], datetime] = _default_now,
        jitter_fn: Callable[[float], float] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._delete_fn = delete_fn or R2StorageService(settings=settings).delete_object
        self._clock = clock
        self._jitter_fn = jitter_fn

    def _open_repo(self) -> tuple[Session, OutboxRepository]:
        session = self._session_factory()
        return session, OutboxRepository(session)

    def _process_claim(self, claim: OutboxClaim) -> str:
        return execute_claimed_deletion(
            claim,
            delete_fn=self._delete_fn,
            outbox_repo_factory=self._open_repo,
            backoff_base_seconds=self._settings.r2_outbox_backoff_base_seconds,
            backoff_max_seconds=self._settings.r2_outbox_backoff_max_seconds,
            clock=self._clock,
            jitter_fn=self._jitter_fn,
            log=logger,
        )

    def sweep_once(self, *, should_stop: Callable[[], bool] | None = None) -> int:
        """Claim one batch, execute R2 deletes outside DB locks, and prune old completed rows."""
        claim_session, claim_repo = self._open_repo()
        try:
            claims = claim_repo.claim_batch(
                batch_size=self._settings.r2_outbox_batch_size,
                lease_seconds=self._settings.r2_outbox_lease_seconds,
                now=self._clock(),
            )
            claim_session.commit()
        except Exception:
            claim_session.rollback()
            raise
        finally:
            claim_session.close()

        processed = 0
        for claim in claims:
            if should_stop is not None and should_stop():
                break
            try:
                self._process_claim(claim)
                processed += 1
            except Exception as exc:
                # Isolate per-item DB failures so remaining claims in this batch proceed.
                logger.warning(
                    "event=r2.outbox.item_error id=%s object_key_sha256=%s error_type=%s",
                    claim.id,
                    claim.object_key_sha256,
                    type(exc).__name__,
                )

        if should_stop is not None and should_stop():
            return processed

        # Bounded retention pruning for completed rows only (never touches failed_terminal).
        prune_session, prune_repo = self._open_repo()
        try:
            pruned = prune_repo.prune_completed(
                retention_days=self._settings.r2_outbox_completed_retention_days,
                batch_size=500,
                now=self._clock(),
            )
            prune_session.commit()
            if pruned > 0:
                logger.info("event=r2.outbox.pruned_completed count=%d", pruned)
        except Exception as exc:
            prune_session.rollback()
            logger.warning("event=r2.outbox.prune_error error_type=%s", type(exc).__name__)
        finally:
            prune_session.close()

        return processed


def _accepts_should_stop(worker: object) -> bool:
    """Return True if ``worker.sweep_once`` accepts a ``should_stop`` keyword argument."""
    sweep_once = getattr(worker, "sweep_once", None)
    if not callable(sweep_once):
        return False
    try:
        sig = inspect.signature(sweep_once)
    except (TypeError, ValueError):
        return False
    for name, param in sig.parameters.items():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if name == "should_stop" and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


async def _mirror_stop_event(
    async_stop: asyncio.Event,
    thread_stop: threading.Event,
) -> None:
    await async_stop.wait()
    thread_stop.set()


async def run_outbox_sweeper(
    stop_event: asyncio.Event,
    settings: Settings,
    *,
    worker_factory: Callable[[], OutboxWorker | None] | None = None,
    thread_stop_event: threading.Event | None = None,
) -> None:
    """Lifespan-managed periodic PostgreSQL R2 deletion outbox sweeper."""
    if not settings.r2_outbox_enabled:
        return

    worker_stop = thread_stop_event or threading.Event()
    mirror_task: asyncio.Task[None] | None = None
    if thread_stop_event is None:
        if stop_event.is_set():
            worker_stop.set()
        mirror_task = asyncio.create_task(_mirror_stop_event(stop_event, worker_stop))

    interval = max(5, settings.r2_outbox_poll_interval_seconds)
    try:
        while not stop_event.is_set() and not worker_stop.is_set():
            worker: OutboxWorker | None
            if worker_factory is not None:
                worker = worker_factory()
            else:
                factory = get_session_factory(settings)
                worker = (
                    OutboxWorker(session_factory=factory, settings=settings)
                    if factory is not None
                    else None
                )

            if stop_event.is_set():
                worker_stop.set()
            if worker is not None and not stop_event.is_set() and not worker_stop.is_set():
                try:
                    if isinstance(worker, OutboxWorker) or _accepts_should_stop(worker):
                        sweep_call: Callable[[], int] = lambda w=worker: w.sweep_once(  # noqa: E731
                            should_stop=worker_stop.is_set
                        )
                    else:
                        sweep_call = worker.sweep_once
                    count = await run_in_tracked_daemon_thread(
                        sweep_call,
                        thread_name="nexora-outbox-sweeper",
                    )
                    if count > 0:
                        logger.info("event=r2.outbox.sweep_processed count=%d", count)
                except Exception as exc:
                    logger.warning("event=r2.outbox.sweep_error error_type=%s", type(exc).__name__)

            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
            except TimeoutError:
                continue
    finally:
        worker_stop.set()
        if mirror_task is not None:
            mirror_task.cancel()
            with suppress(asyncio.CancelledError):
                await mirror_task
