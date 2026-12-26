"""Application exceptions and consistent FastAPI JSON error handlers.

Response payloads match the frontend TypeScript ``normalizeApiError`` contract:
``code``, ``message``, ``detail``, and ``request_id``. Internal tracebacks,
connection strings, and secrets are never exposed to clients.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.logging import request_id_var

logger = logging.getLogger("nexora.errors")


class NexoraError(Exception):
    """Base domain exception with HTTP status and machine-readable code."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "APP_ERROR",
        status_code: int = status.HTTP_400_BAD_REQUEST,
        details: Any | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code
        self.details = details
        self.headers = headers


class ServiceUnavailableError(NexoraError):
    """Raised when an external integration (Neon, Clerk, R2, Gemini) is not configured/ready."""

    def __init__(self, message: str, *, code: str = "SERVICE_UNAVAILABLE") -> None:
        super().__init__(
            message,
            code=code,
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )


class ForbiddenWorkspaceError(NexoraError):
    """Raised when a caller attempts unauthorized access to a workspace or resource."""

    def __init__(
        self,
        message: str = "You do not have permission to access this workspace.",
    ) -> None:
        super().__init__(
            message,
            code="WORKSPACE_FORBIDDEN",
            status_code=status.HTTP_403_FORBIDDEN,
        )


class ResourceNotFoundError(NexoraError):
    """Raised when an authorized resource does not exist."""

    def __init__(self, message: str = "Requested resource was not found.") -> None:
        super().__init__(
            message,
            code="NOT_FOUND",
            status_code=status.HTTP_404_NOT_FOUND,
        )


class AuthenticationError(NexoraError):
    """Raised when a caller's authentication token is missing, invalid, or expired."""

    def __init__(
        self,
        message: str = "Authentication credentials are missing or invalid.",
        *,
        code: str = "AUTH_INVALID",
    ) -> None:
        super().__init__(
            message,
            code=code,
            status_code=status.HTTP_401_UNAUTHORIZED,
        )


class ConflictError(NexoraError):
    """Raised when an operation violates a uniqueness or state invariant."""

    def __init__(self, message: str, *, code: str = "CONFLICT") -> None:
        super().__init__(
            message,
            code=code,
            status_code=status.HTTP_409_CONFLICT,
        )


class GoneError(NexoraError):
    """Raised when an invitation or resource has expired or been revoked."""

    def __init__(self, message: str, *, code: str = "RESOURCE_EXPIRED") -> None:
        super().__init__(
            message,
            code=code,
            status_code=status.HTTP_410_GONE,
        )


class UnprocessableDocumentError(NexoraError):
    """Raised when an uploaded file fails extension, MIME, size, or content verification."""

    def __init__(self, message: str, *, code: str = "DOCUMENT_VALIDATION_FAILED") -> None:
        super().__init__(
            message,
            code=code,
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        )


class RateLimitExceededError(NexoraError):
    """Raised when an in-process sliding-window rate limiter rejects a request."""

    def __init__(
        self,
        message: str = "Rate limit exceeded. Please wait before retrying.",
        *,
        headers: dict[str, str] | None = None,
        code: str = "RATE_LIMITED",
    ) -> None:
        super().__init__(
            message,
            code=code,
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            headers=headers,
        )


class PayloadTooLargeError(NexoraError):
    """Raised when a streamed request body exceeds its configured maximum byte size."""

    def __init__(
        self,
        message: str = "Request payload exceeds the maximum allowed size.",
        *,
        code: str = "PAYLOAD_TOO_LARGE",
    ) -> None:
        super().__init__(
            message,
            code=code,
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
        )


class BadRequestError(NexoraError):
    """Raised when a raw HTTP header or request framing value is malformed."""

    def __init__(self, message: str, *, code: str = "BAD_REQUEST") -> None:
        super().__init__(
            message,
            code=code,
            status_code=status.HTTP_400_BAD_REQUEST,
        )


def _error_payload(
    *,
    code: str,
    message: str,
    details: Any | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "code": code,
        "message": message,
        "detail": message,
        "request_id": request_id_var.get(),
    }
    if details is not None:
        body["details"] = details
    return body


def register_exception_handlers(app: FastAPI) -> None:
    """Attach consistent JSON exception handlers to the FastAPI application."""

    @app.exception_handler(NexoraError)
    async def handle_nexora_error(_request: Request, exc: NexoraError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=_error_payload(code=exc.code, message=exc.message, details=exc.details),
            headers=exc.headers,
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(
        _request: Request,
        exc: StarletteHTTPException,
    ) -> JSONResponse:
        detail = exc.detail
        if isinstance(detail, dict):
            message = str(detail.get("message") or "Request failed.")
            code = str(detail.get("code") or f"HTTP_{exc.status_code}")
        else:
            message = str(detail) if detail else "Request failed."
            code = f"HTTP_{exc.status_code}"

        return JSONResponse(
            status_code=exc.status_code,
            content=_error_payload(code=code, message=message),
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        _request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        sanitized_errors = [
            {
                "field": ".".join(str(part) for part in err.get("loc", ())),
                "message": err.get("msg", "Invalid value."),
                "type": err.get("type", "validation_error"),
            }
            for err in exc.errors()
        ]
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content=_error_payload(
                code="VALIDATION_ERROR",
                message="Request validation failed.",
                details=sanitized_errors,
            ),
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled exception on %s %s: %s", request.method, request.url.path, exc)
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=_error_payload(
                code="INTERNAL_SERVER_ERROR",
                message="An unexpected server error occurred. Reference request_id when reporting.",
            ),
        )
