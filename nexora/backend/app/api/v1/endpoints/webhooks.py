"""Svix-verified Clerk webhook endpoint with atomic idempotent event tracking."""

from __future__ import annotations

from fastapi import APIRouter, Request

from app.api.deps import SettingsDep, WebhookRateLimitDep
from app.core.exceptions import (
    AuthenticationError,
    BadRequestError,
    PayloadTooLargeError,
    ServiceUnavailableError,
)
from app.core.security import verify_clerk_webhook_payload
from app.core.webhook_body import BodyLimitError, read_body_with_limit
from app.db.session import get_session_factory
from app.services.auth_service import AuthSyncService

router = APIRouter(prefix="/webhooks")


@router.post(
    "/clerk",
    summary="Receive verified Clerk lifecycle webhooks",
    description=(
        "Applies independent Tier B2 rate limiting, enforces clerk_webhook_max_body_bytes "
        "incrementally while streaming BEFORE buffering, verifies Svix signature headers "
        "BEFORE opening a database session, then atomically claims svix-id in webhook_events."
    ),
)
async def clerk_webhook(
    request: Request,
    settings: SettingsDep,
    _rate_limit: WebhookRateLimitDep,
) -> dict[str, str]:
    headers = {k.lower(): v for k, v in request.headers.items()}
    try:
        raw_body = await read_body_with_limit(
            request.stream(),
            headers=request.headers,
            max_bytes=settings.clerk_webhook_max_body_bytes,
        )
    except BodyLimitError as exc:
        if exc.status_code == 413:
            raise PayloadTooLargeError(exc.message, code=exc.code) from exc
        raise BadRequestError(exc.message, code=exc.code) from exc

    event = verify_clerk_webhook_payload(
        raw_body=raw_body,
        headers=headers,
        settings=settings,
    )
    svix_id = headers.get("svix-id", "").strip()
    if not svix_id:
        raise AuthenticationError(
            "Missing required Svix webhook verification headers.",
            code="WEBHOOK_HEADERS_MISSING",
        )

    factory = get_session_factory(settings)
    if factory is None:
        raise ServiceUnavailableError(
            "Neon PostgreSQL is not configured. Set a valid DATABASE_URL in backend/.env.",
            code="DATABASE_UNCONFIGURED",
        )

    session = factory()
    try:
        auth_service = AuthSyncService(session=session, settings=settings)
        outcome = auth_service.process_clerk_webhook(event, event_id=svix_id)
        return {"status": "ok", "outcome": outcome}
    finally:
        session.close()
