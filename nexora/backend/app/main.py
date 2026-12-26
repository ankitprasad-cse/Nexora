"""FastAPI application entry point for Nexora.

Run locally from ``backend/`` with:
    uvicorn app.main:app --reload --port 8000
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import __version__
from app.api.deps import build_rate_limiter_registry
from app.api.v1.router import api_v1_router
from app.core.config import Settings, get_settings
from app.core.exceptions import register_exception_handlers
from app.core.logging import configure_logging
from app.core.middleware import RequestContextMiddleware
from app.core.startup import validate_production_startup
from app.db.session import (
    active_background_db_workers,
    dispose_engine_if_idle,
    reset_engine_shutdown_state,
)
from app.services.ingestion_service import run_recovery_sweeper
from app.services.outbox_worker import run_outbox_sweeper

logger = logging.getLogger("nexora.app")
_SHUTDOWN_TASK_TIMEOUT_SECONDS = 10.0


@asynccontextmanager
async def lifespan(lifespan_app: FastAPI) -> AsyncIterator[None]:
    """Startup and shutdown hooks without assuming external services are online."""
    settings: Settings = lifespan_app.state.settings
    validate_production_startup(settings)
    reset_engine_shutdown_state()
    logger.info(
        "Starting %s v%s (env=%s db=%s clerk=%s r2=%s gemini=%s)",
        settings.app_name,
        __version__,
        settings.app_env,
        settings.is_database_configured,
        settings.is_clerk_configured,
        settings.is_r2_configured,
        settings.is_gemini_configured,
    )
    stop_event = asyncio.Event()
    thread_stop_event = threading.Event()
    tasks: list[asyncio.Task[None]] = []
    if settings.ingestion_recovery_enabled and settings.app_env != "test":
        tasks.append(
            asyncio.create_task(
                run_recovery_sweeper(stop_event, settings, thread_stop_event=thread_stop_event)
            )
        )
    if settings.r2_outbox_enabled and settings.app_env != "test":
        tasks.append(
            asyncio.create_task(
                run_outbox_sweeper(stop_event, settings, thread_stop_event=thread_stop_event)
            )
        )
    try:
        yield
    finally:
        thread_stop_event.set()
        stop_event.set()
        if tasks:
            _done, pending = await asyncio.wait(tasks, timeout=_SHUTDOWN_TASK_TIMEOUT_SECONDS)
            for task in pending:
                task.cancel()
            for task in pending:
                with suppress(asyncio.CancelledError):
                    await task
        if dispose_engine_if_idle(shutting_down=True):
            logger.info("Shutdown complete for %s", settings.app_name)
        else:
            logger.warning(
                "Deferred engine disposal for %s: %d background worker thread(s) still active.",
                settings.app_name,
                active_background_db_workers(),
            )


def create_app(settings_override: Settings | None = None) -> FastAPI:
    """Create and configure the Nexora FastAPI application."""
    settings = settings_override or get_settings()
    configure_logging(settings.log_level)

    app = FastAPI(
        title=settings.app_name,
        version=__version__,
        description=(
            "Nexora — Your Knowledge. Beyond Limits. "
            "REST API backend (Phases 1–15 complete: auth, workspaces, RBAC, R2 ingestion, "
            "hybrid search, Knowledge Chat, isolated General Chat, Study Tools, and "
            "Knowledge Graph with provenance; Phase 16 hardened and rate-limited)."
        ),
        openapi_url=f"{settings.api_v1_prefix}/openapi.json",
        docs_url="/docs",
        redoc_url="/redoc",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.rate_limiters = build_rate_limiter_registry(settings)

    # Inner middleware: correlation ID and safe request access logging.
    app.add_middleware(RequestContextMiddleware)

    # Outer middleware: strict CORS allowlist (never wildcard '*' with credentials).
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
        expose_headers=[
            "X-Request-ID",
            "Retry-After",
            "X-RateLimit-Limit",
            "X-RateLimit-Remaining",
            "X-RateLimit-Reset",
        ],
    )

    # Consistent JSON error responses aligned with the frontend Axios client.
    register_exception_handlers(app)

    # Mount versioned API router.
    app.include_router(api_v1_router, prefix=settings.api_v1_prefix)

    @app.get("/", include_in_schema=False)
    def root() -> dict[str, str]:
        return {
            "service": settings.app_name,
            "version": __version__,
            "docs": "/docs",
            "health": f"{settings.api_v1_prefix}/health",
        }

    return app


app = create_app()
