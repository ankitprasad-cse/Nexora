"""Clerk JWT verification, Svix webhook verification, and invitation token hashing.

Never trusts frontend-supplied user IDs, never stores raw invitation tokens, and
never fabricates authenticated sessions when CLERK_SECRET_KEY is unset.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from fastapi import Request

from app.core.config import Settings
from app.core.exceptions import AuthenticationError, ServiceUnavailableError

logger = logging.getLogger("nexora.security")

_UNSAFE_HTTP_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


@dataclass(frozen=True)
class VerifiedClerkIdentity:
    """Trusted identity claims extracted solely from a verified Clerk JWT."""

    clerk_user_id: str
    session_id: str | None
    email: str | None
    full_name: str | None
    avatar_url: str | None


def generate_invitation_token() -> str:
    """Generate a cryptographically secure, URL-safe opaque invitation token."""
    return secrets.token_urlsafe(32)


def hash_invitation_token(raw_token: str) -> str:
    """Return the SHA-256 hex digest of an invitation token for safe DB storage."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def verify_invitation_token_digest(raw_token: str, expected_hash: str) -> bool:
    """Constant-time verification preventing timing side-channels on token digests."""
    computed = hash_invitation_token(raw_token)
    return hmac.compare_digest(computed, expected_hash)


def _extract_bearer_token(request: Request) -> str | None:
    auth_header = request.headers.get("Authorization", "").strip()
    if not auth_header:
        return None
    parts = auth_header.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise AuthenticationError(
            "Malformed Authorization header. Expected 'Bearer <token>'.",
            code="AUTH_MALFORMED_HEADER",
        )
    return parts[1].strip()


def _enforce_cookie_origin_check(request: Request, settings: Settings) -> None:
    """Block cross-origin CSRF when a state-changing request relies solely on __session cookie."""
    if request.method.upper() not in _UNSAFE_HTTP_METHODS:
        return
    origin = request.headers.get("Origin", "").strip().rstrip("/")
    allowed = set(settings.clerk_authorized_party_list)
    if not origin or origin not in allowed:
        raise AuthenticationError(
            "Cross-origin cookie-authenticated mutation rejected. Send an Authorization Bearer "
            "header from an allowed origin.",
            code="AUTH_ORIGIN_FORBIDDEN",
        )


@lru_cache(maxsize=4)
def _cached_clerk_client(secret_fingerprint: str, secret_value: str) -> Any:
    """Reuse Clerk SDK client per secret fingerprint to preserve JWKS & connection caching."""
    del secret_fingerprint
    from clerk_backend_api import Clerk

    return Clerk(bearer_auth=secret_value)


def _build_clerk_client(settings: Settings) -> Any:
    if not settings.is_clerk_configured or settings.clerk_secret_key is None:
        raise ServiceUnavailableError(
            "Clerk authentication is not configured. Set CLERK_SECRET_KEY in backend/.env.",
            code="CLERK_UNCONFIGURED",
        )
    secret_value = settings.clerk_secret_key.get_secret_value().strip()
    fingerprint = hashlib.sha256(secret_value.encode("utf-8")).hexdigest()[:16]
    return _cached_clerk_client(fingerprint, secret_value)


def verify_clerk_request(request: Request, settings: Settings) -> VerifiedClerkIdentity:
    """Verify an incoming FastAPI request using Clerk's official backend SDK (JWKS).

    Checks signature, expiry, authorized parties (``azp``), optional ``audience``, and
    optional ``issuer``. Reuses a cached Clerk client so JWKS caching & key rotation
    handling stay active across requests.

    Raises:
        ServiceUnavailableError (503): When Clerk auth or required prod settings are unset.
        AuthenticationError (401): When the token is missing, malformed, expired, or invalid.
    """
    bearer = _extract_bearer_token(request)
    has_session_cookie = bool(request.cookies.get("__session"))
    if bearer is None and not has_session_cookie:
        raise AuthenticationError(
            "Authentication token is required.",
            code="AUTH_MISSING",
        )

    if bearer is None and has_session_cookie:
        _enforce_cookie_origin_check(request, settings)

    authorized_parties = settings.clerk_authorized_party_list
    if settings.app_env in {"production", "staging"} and not authorized_parties:
        raise ServiceUnavailableError(
            "CLERK_AUTHORIZED_PARTIES must be configured in staging/production.",
            code="CLERK_AZP_UNCONFIGURED",
        )

    clerk = _build_clerk_client(settings)

    from clerk_backend_api import AuthenticateRequestOptions

    option_kwargs: dict[str, Any] = {
        "authorized_parties": authorized_parties or None,
    }
    if settings.clerk_audience and settings.clerk_audience.strip():
        option_kwargs["audience"] = settings.clerk_audience.strip()
    if settings.clerk_jwt_key is not None:
        jwt_key_val = settings.clerk_jwt_key.get_secret_value().strip()
        if jwt_key_val:
            option_kwargs["jwt_key"] = jwt_key_val

    options = AuthenticateRequestOptions(**option_kwargs)

    try:
        state = clerk.authenticate_request(request, options)
    except Exception as exc:
        logger.warning("Clerk token verification failed: %s", type(exc).__name__)
        raise AuthenticationError(
            "Invalid or unverifiable authentication token.",
            code="AUTH_INVALID",
        ) from exc

    if not state.is_signed_in or not state.payload:
        reason_text = str(getattr(state, "reason", "") or "").lower()
        if "expired" in reason_text:
            raise AuthenticationError(
                "Authentication token has expired. Please sign in again.",
                code="AUTH_EXPIRED",
            )
        raise AuthenticationError(
            "Authentication token is invalid or revoked.",
            code="AUTH_INVALID",
        )

    payload: dict[str, Any] = state.payload
    expected_issuer = (settings.clerk_issuer or "").strip().rstrip("/")
    if expected_issuer:
        token_issuer = str(payload.get("iss") or "").strip().rstrip("/")
        if token_issuer != expected_issuer:
            raise AuthenticationError(
                "Authentication token issuer is not trusted.",
                code="AUTH_ISSUER_INVALID",
            )

    clerk_user_id = str(payload.get("sub") or "").strip()
    if not clerk_user_id:
        raise AuthenticationError(
            "Authentication token is missing the subject claim.",
            code="AUTH_INVALID",
        )

    return VerifiedClerkIdentity(
        clerk_user_id=clerk_user_id,
        session_id=str(payload.get("sid")) if payload.get("sid") else None,
        email=str(payload.get("email")).strip().lower() if payload.get("email") else None,
        full_name=str(payload.get("name")).strip() if payload.get("name") else None,
        avatar_url=str(payload.get("image_url")).strip() if payload.get("image_url") else None,
    )


def fetch_clerk_user_profile(clerk_user_id: str, settings: Settings) -> dict[str, str | None]:
    """Fetch authoritative email, full name, and avatar from Clerk's Backend API."""
    clerk = _build_clerk_client(settings)
    try:
        user = clerk.users.get(user_id=clerk_user_id)
    except Exception as exc:
        logger.warning("Clerk user profile lookup failed: %s", type(exc).__name__)
        raise ServiceUnavailableError(
            "Unable to load verified user profile from Clerk.",
            code="CLERK_PROFILE_UNAVAILABLE",
        ) from exc

    primary_email: str | None = None
    primary_id = getattr(user, "primary_email_address_id", None)
    for addr in getattr(user, "email_addresses", None) or []:
        if primary_id and getattr(addr, "id", None) == primary_id:
            primary_email = getattr(addr, "email_address", None)
            break
        if primary_email is None:
            primary_email = getattr(addr, "email_address", None)

    first = (getattr(user, "first_name", None) or "").strip()
    last = (getattr(user, "last_name", None) or "").strip()
    full_name = f"{first} {last}".strip() or None
    avatar_url = getattr(user, "image_url", None)

    return {
        "email": primary_email.strip().lower() if primary_email else None,
        "full_name": full_name,
        "avatar_url": str(avatar_url).strip() if avatar_url else None,
    }


def verify_clerk_webhook_payload(
    *,
    raw_body: bytes,
    headers: dict[str, str],
    settings: Settings,
) -> dict[str, Any]:
    """Verify Clerk webhook signatures using Svix raw-body verification."""
    if not settings.is_clerk_webhook_configured or settings.clerk_webhook_signing_secret is None:
        raise ServiceUnavailableError(
            "Clerk webhook secret is not configured. Set CLERK_WEBHOOK_SIGNING_SECRET.",
            code="CLERK_WEBHOOK_UNCONFIGURED",
        )
    secret = settings.clerk_webhook_signing_secret.get_secret_value().strip()

    from svix.webhooks import Webhook, WebhookVerificationError

    svix_headers = {
        "svix-id": headers.get("svix-id", "").strip(),
        "svix-timestamp": headers.get("svix-timestamp", "").strip(),
        "svix-signature": headers.get("svix-signature", "").strip(),
    }
    if not all(svix_headers.values()):
        raise AuthenticationError(
            "Missing required Svix webhook verification headers.",
            code="WEBHOOK_HEADERS_MISSING",
        )

    try:
        webhook = Webhook(secret)
        payload = webhook.verify(raw_body, svix_headers)
    except WebhookVerificationError as exc:
        raise AuthenticationError(
            "Invalid Clerk webhook signature.",
            code="WEBHOOK_SIGNATURE_INVALID",
        ) from exc

    if not isinstance(payload, dict):
        raise AuthenticationError("Unexpected webhook payload format.", code="WEBHOOK_INVALID")
    return payload
