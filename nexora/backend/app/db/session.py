"""Lazy SQLAlchemy engine and session management for Neon PostgreSQL.

The engine is NOT created at module import time and never assumes the database is
reachable. Importing ``app.main`` succeeds even before Neon credentials are supplied.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable, Generator
from contextlib import suppress
from typing import Literal, TypeVar

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings, get_settings

logger = logging.getLogger("nexora.db")

_T = TypeVar("_T")
_db_state_lock = threading.Lock()
_active_worker_threads = 0
_shutting_down = False
_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None

DatabaseStatus = Literal["connected", "unreachable", "unconfigured"]


def _get_or_create_engine_locked(settings: Settings | None = None) -> Engine | None:
    """Lazily create engine and session factory. Caller must hold ``_db_state_lock``.

    Constructs both objects in locals before updating shared globals so a failure in
    ``sessionmaker()`` cannot leave ``_engine`` initialized without ``_session_factory``.
    """
    global _engine, _session_factory

    if _shutting_down:
        return None
    if _engine is not None:
        return _engine

    cfg = settings or get_settings()
    database_url = cfg.get_database_url()
    if database_url is None:
        return None

    engine = create_engine(
        database_url,
        pool_pre_ping=True,  # Essential for Neon serverless scale-to-zero reconnects.
        pool_size=cfg.db_pool_size,
        max_overflow=cfg.db_max_overflow,
        pool_timeout=cfg.db_pool_timeout_seconds,
        pool_recycle=300,
        echo=cfg.db_echo,
    )
    factory = sessionmaker(
        bind=engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )
    _engine = engine
    _session_factory = factory
    return _engine


def get_engine(settings: Settings | None = None) -> Engine | None:
    """Lazily construct and cache the SQLAlchemy engine if a real DATABASE_URL is set."""
    with _db_state_lock:
        return _get_or_create_engine_locked(settings)


def get_session_factory(settings: Settings | None = None) -> sessionmaker[Session] | None:
    """Return the cached session factory, or None if unconfigured or shutting down."""
    with _db_state_lock:
        if _shutting_down:
            return None
        if _session_factory is None:
            _get_or_create_engine_locked(settings)
        return _session_factory


def get_db_session() -> Generator[Session, None, None]:
    """FastAPI dependency yielding a database session when Neon is configured.

    Raises a clean ``RuntimeError`` if called on a DB-dependent route before
    valid ``DATABASE_URL`` credentials are provided.
    """
    factory = get_session_factory()
    if factory is None:
        raise RuntimeError("Database is not configured. Set a valid DATABASE_URL in backend/.env.")

    session = factory()
    try:
        yield session
    finally:
        session.close()


def check_database_connection(settings: Settings | None = None) -> DatabaseStatus:
    """Perform a real, lightweight ``SELECT 1`` check without fabricating connectivity."""
    cfg = settings or get_settings()
    if not cfg.is_database_configured:
        return "unconfigured"

    engine = get_engine(cfg)
    if engine is None:
        return "unconfigured"

    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return "connected"
    except SQLAlchemyError as exc:
        logger.warning("Database health check failed: %s", type(exc).__name__)
        return "unreachable"


def _increment_active_worker() -> None:
    global _active_worker_threads
    with _db_state_lock:
        _active_worker_threads += 1


def _decrement_active_worker() -> None:
    global _active_worker_threads
    with _db_state_lock:
        _active_worker_threads = max(0, _active_worker_threads - 1)


def reset_engine_shutdown_state() -> None:
    """Allow lazy engine initialization again (called at FastAPI lifespan startup).

    Because ``dispose_engine_if_idle(shutting_down=True)`` latches ``_shutting_down``
    until reset, any standalone caller or test invoking ``get_engine()`` or
    ``get_session_factory()`` in the same process after a ``TestClient`` / ``lifespan``
    context exits must call this helper (or enter a new ``lifespan``) first.
    """
    global _shutting_down
    with _db_state_lock:
        _shutting_down = False


def active_background_db_workers() -> int:
    """Return the count of currently executing tracked background DB worker threads."""
    with _db_state_lock:
        return _active_worker_threads


async def run_in_tracked_daemon_thread(
    fn: Callable[[], _T],
    *,
    thread_name: str,
) -> _T:
    """Run a blocking DB worker callable in a tracked daemon thread.

    Unlike ``asyncio.to_thread``, cancelling the awaiting task does not leave a
    non-daemon executor thread blocking interpreter exit, and
    ``dispose_engine_if_idle()`` will never dispose the engine while this thread
    is still active. Non-``Exception`` ``BaseException`` subclasses (for example
    ``SystemExit`` or ``KeyboardInterrupt``) are wrapped in ``RuntimeError`` so a
    misbehaving worker thread cannot terminate the event loop unexpectedly.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future[_T] = loop.create_future()

    def _runner() -> None:
        notify: Callable[[], None] | None = None
        try:
            result = fn()
        except Exception as exc:
            notify = lambda e=exc: None if future.done() else future.set_exception(e)  # noqa: E731
        except BaseException as exc:
            logger.error(
                "Tracked background worker thread %s aborted with %s.",
                thread_name,
                type(exc).__name__,
            )
            wrapped = RuntimeError(
                f"Background worker thread '{thread_name}' aborted with {type(exc).__name__}."
            )
            notify = lambda e=wrapped: None if future.done() else future.set_exception(e)  # noqa: E731
        else:
            notify = lambda r=result: None if future.done() else future.set_result(r)  # noqa: E731
        finally:
            # Decrement before waking the awaiter so callers observing completion
            # immediately see active_background_db_workers() == 0.
            _decrement_active_worker()
            if notify is not None:
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(notify)

    thread = threading.Thread(target=_runner, name=thread_name, daemon=True)
    # Increment before thread.start() so shutdown cannot observe 0 during startup.
    _increment_active_worker()
    try:
        thread.start()
    except Exception:
        _decrement_active_worker()
        raise
    return await future


def dispose_engine() -> None:
    """Cleanly close pooled database connections during FastAPI shutdown."""
    global _engine, _session_factory
    with _db_state_lock:
        engine = _engine
        _engine = None
        _session_factory = None
    if engine is not None:
        engine.dispose()


def dispose_engine_if_idle(*, shutting_down: bool = False) -> bool:
    """Dispose the engine only when zero tracked background DB worker threads are active.

    When ``shutting_down=True``, marks engine state as shutting down atomically
    under ``_db_state_lock`` so concurrent callers cannot recreate an engine even
    if disposal is deferred while a tracked worker thread finishes.

    Returns ``True`` when the engine was disposed (or already uninitialized), or
    ``False`` when disposal was skipped safely to avoid racing an active thread.
    """
    global _engine, _session_factory, _shutting_down
    with _db_state_lock:
        if shutting_down:
            _shutting_down = True
        if _active_worker_threads > 0:
            return False
        engine = _engine
        _engine = None
        _session_factory = None
    if engine is not None:
        engine.dispose()
    return True
