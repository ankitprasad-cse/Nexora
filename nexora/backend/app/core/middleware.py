"""Request-ID correlation and structured access logging middleware."""

from __future__ import annotations

import logging
import time
import uuid

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint

from app.core.logging import request_id_var

logger = logging.getLogger("nexora.http")


class RequestContextMiddleware(BaseHTTPMiddleware):
    """Assign a unique ``X-Request-ID`` and log request method, path, status, and duration."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        incoming_id = request.headers.get("X-Request-ID", "").strip()
        # Accept safe short caller-supplied IDs; otherwise mint a fresh UUID.
        request_id = (
            incoming_id
            if incoming_id and len(incoming_id) <= 64 and incoming_id.replace("-", "").isalnum()
            else str(uuid.uuid4())
        )

        token = request_id_var.set(request_id)
        started = time.perf_counter()

        try:
            response = await call_next(request)
        except Exception:
            duration_ms = round((time.perf_counter() - started) * 1000, 2)
            logger.error(
                "method=%s path=%s status=500 duration_ms=%s",
                request.method,
                request.url.path,
                duration_ms,
            )
            raise
        else:
            duration_ms = round((time.perf_counter() - started) * 1000, 2)
            response.headers["X-Request-ID"] = request_id
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
            path = request.url.path
            if path.startswith("/api/v1/") and not path.startswith("/api/v1/health"):
                response.headers.setdefault("Cache-Control", "no-store")
            rate_headers = getattr(request.state, "rate_limit_headers", None)
            if isinstance(rate_headers, dict):
                for header_name, header_value in rate_headers.items():
                    response.headers.setdefault(header_name, str(header_value))
            logger.info(
                "method=%s path=%s status=%s duration_ms=%s",
                request.method,
                path,
                response.status_code,
                duration_ms,
            )
            return response
        finally:
            request_id_var.reset(token)
