"""Tests for invitation token hashing, Clerk JWT verification errors, and Svix webhooks."""

from __future__ import annotations

import hashlib
import secrets
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.requests import Request

from app.core.config import Settings
from app.core.exceptions import AuthenticationError, ServiceUnavailableError
from app.core.logging import _redact_text
from app.core.security import (
    _build_clerk_client,
    _cached_clerk_client,
    generate_invitation_token,
    hash_invitation_token,
    verify_clerk_request,
    verify_clerk_webhook_payload,
    verify_invitation_token_digest,
)


def _make_request(
    *,
    method: str = "GET",
    authorization: str | None = None,
    origin: str | None = None,
    cookies: dict[str, str] | None = None,
) -> Request:
    headers: list[tuple[bytes, bytes]] = []
    if authorization is not None:
        headers.append((b"authorization", authorization.encode("latin-1")))
    if origin is not None:
        headers.append((b"origin", origin.encode("latin-1")))
    if cookies:
        cookie_str = "; ".join(f"{k}={v}" for k, v in cookies.items())
        headers.append((b"cookie", cookie_str.encode("latin-1")))
    scope = {
        "type": "http",
        "method": method,
        "path": "/api/v1/workspaces",
        "headers": headers,
        "query_string": b"",
    }
    return Request(scope)


def _clerk_settings(
    secret: str | None = "sk_test_mock_secret_123",
    webhook_secret: str | None = "whsec_mock_secret_123",
    *,
    app_env: str = "test",
    authorized_parties: str = "http://localhost:5173",
    issuer: str | None = None,
    audience: str | None = None,
) -> Settings:
    return Settings(
        _env_file=None,
        app_env=app_env,  # type: ignore[arg-type]
        cors_origins="http://localhost:5173",
        clerk_secret_key=secret,
        clerk_webhook_signing_secret=webhook_secret,
        clerk_authorized_parties=authorized_parties,
        clerk_issuer=issuer,
        clerk_audience=audience,
        rate_limit_hmac_secret=secrets.token_urlsafe(32) if app_env == "production" else None,
    )


def test_invitation_token_generation_and_hashing() -> None:
    token_a = generate_invitation_token()
    token_b = generate_invitation_token()
    assert token_a != token_b
    assert len(token_a) >= 32

    digest = hash_invitation_token(token_a)
    assert digest != token_a
    assert len(digest) == 64
    assert digest == hashlib.sha256(token_a.encode("utf-8")).hexdigest()
    assert verify_invitation_token_digest(token_a, digest) is True
    assert verify_invitation_token_digest(token_b, digest) is False


def test_missing_and_malformed_authorization_headers_return_401() -> None:
    settings = _clerk_settings()
    with pytest.raises(AuthenticationError) as missing_exc:
        verify_clerk_request(_make_request(), settings)
    assert missing_exc.value.code == "AUTH_MISSING"
    assert missing_exc.value.status_code == 401

    for bad_header in ("Token abc", "Bearer", "Bearer    "):
        with pytest.raises(AuthenticationError) as malformed_exc:
            verify_clerk_request(_make_request(authorization=bad_header), settings)
        assert malformed_exc.value.code == "AUTH_MALFORMED_HEADER"


def test_cookie_mutation_from_untrusted_origin_rejected() -> None:
    settings = _clerk_settings(authorized_parties="http://localhost:5173")
    req = _make_request(
        method="POST",
        cookies={"__session": "cookie.jwt.token"},
        origin="https://evil.example",
    )
    with pytest.raises(AuthenticationError) as exc:
        verify_clerk_request(req, settings)
    assert exc.value.code == "AUTH_ORIGIN_FORBIDDEN"


def test_wildcard_authorized_parties_rejected_and_prod_requires_azp() -> None:
    with pytest.raises(ValidationError):
        _clerk_settings(authorized_parties="https://*.example.com")

    prod_no_azp = _clerk_settings(app_env="production", authorized_parties="")
    req = _make_request(authorization="Bearer some.jwt.token")
    with pytest.raises(ServiceUnavailableError) as exc:
        verify_clerk_request(req, prod_no_azp)
    assert exc.value.code == "CLERK_AZP_UNCONFIGURED"


def test_unconfigured_clerk_secret_returns_503() -> None:
    settings = _clerk_settings(secret=None)
    req = _make_request(authorization="Bearer some.jwt.token")
    with pytest.raises(ServiceUnavailableError) as exc:
        verify_clerk_request(req, settings)
    assert exc.value.code == "CLERK_UNCONFIGURED"
    assert exc.value.status_code == 503


def test_clerk_client_cached_by_secret_fingerprint() -> None:
    _cached_clerk_client.cache_clear()
    sentinel_a = object()
    sentinel_b = object()
    with patch("clerk_backend_api.Clerk", side_effect=[sentinel_a, sentinel_b]) as ctor:
        c1 = _build_clerk_client(_clerk_settings(secret="sk_test_alpha_111"))
        c2 = _build_clerk_client(_clerk_settings(secret="sk_test_alpha_111"))
        c3 = _build_clerk_client(_clerk_settings(secret="sk_test_beta_222"))
        assert c1 is c2
        assert c3 is not c1
        assert ctor.call_count == 2
    _cached_clerk_client.cache_clear()


def test_expired_invalid_and_wrong_issuer_tokens_return_401() -> None:
    settings = _clerk_settings(issuer="https://trusted.clerk.accounts.dev")
    req = _make_request(authorization="Bearer fake.jwt.token")

    mock_expired = MagicMock()
    mock_expired.authenticate_request.return_value = SimpleNamespace(
        is_signed_in=False,
        reason="token-expired",
        payload=None,
    )
    with patch("app.core.security._build_clerk_client", return_value=mock_expired):
        with pytest.raises(AuthenticationError) as exc_exp:
            verify_clerk_request(req, settings)
        assert exc_exp.value.code == "AUTH_EXPIRED"

    mock_invalid = MagicMock()
    mock_invalid.authenticate_request.return_value = SimpleNamespace(
        is_signed_in=False,
        reason="token-invalid-signature",
        payload=None,
    )
    with patch("app.core.security._build_clerk_client", return_value=mock_invalid):
        with pytest.raises(AuthenticationError) as exc_inv:
            verify_clerk_request(req, settings)
        assert exc_inv.value.code == "AUTH_INVALID"

    mock_wrong_iss = MagicMock()
    mock_wrong_iss.authenticate_request.return_value = SimpleNamespace(
        is_signed_in=True,
        reason=None,
        payload={"sub": "user_1", "iss": "https://attacker.clerk.accounts.dev"},
    )
    with patch("app.core.security._build_clerk_client", return_value=mock_wrong_iss):
        with pytest.raises(AuthenticationError) as exc_iss:
            verify_clerk_request(req, settings)
        assert exc_iss.value.code == "AUTH_ISSUER_INVALID"

    mock_no_sub = MagicMock()
    mock_no_sub.authenticate_request.return_value = SimpleNamespace(
        is_signed_in=True,
        reason=None,
        payload={"sid": "sess_1", "iss": "https://trusted.clerk.accounts.dev"},
    )
    with patch("app.core.security._build_clerk_client", return_value=mock_no_sub):
        with pytest.raises(AuthenticationError) as exc_sub:
            verify_clerk_request(req, settings)
        assert exc_sub.value.code == "AUTH_INVALID"


def test_valid_clerk_token_extracts_verified_identity() -> None:
    settings = _clerk_settings(issuer="https://trusted.clerk.accounts.dev")
    req = _make_request(authorization="Bearer valid.jwt.token")
    mock_client = MagicMock()
    mock_client.authenticate_request.return_value = SimpleNamespace(
        is_signed_in=True,
        reason=None,
        payload={
            "sub": "user_clerk_123",
            "sid": "sess_abc",
            "iss": "https://trusted.clerk.accounts.dev/",
            "email": "Alice@University.EDU ",
            "name": " Alice Smith ",
        },
    )
    with patch("app.core.security._build_clerk_client", return_value=mock_client):
        identity = verify_clerk_request(req, settings)
    assert identity.clerk_user_id == "user_clerk_123"
    assert identity.session_id == "sess_abc"
    assert identity.email == "alice@university.edu"
    assert identity.full_name == "Alice Smith"


def test_webhook_unconfigured_missing_headers_and_log_redaction() -> None:
    with pytest.raises(ServiceUnavailableError) as uncfg:
        verify_clerk_webhook_payload(
            raw_body=b"{}",
            headers={},
            settings=_clerk_settings(webhook_secret=None),
        )
    assert uncfg.value.code == "CLERK_WEBHOOK_UNCONFIGURED"

    with pytest.raises(AuthenticationError) as missing:
        verify_clerk_webhook_payload(
            raw_body=b"{}",
            headers={"svix-id": "msg_1"},
            settings=_clerk_settings(),
        )
    assert missing.value.code == "WEBHOOK_HEADERS_MISSING"

    redacted = _redact_text("secret=whsec_AbCdEf123456+/= key=sk_test_xyz123")
    assert "whsec_AbCdEf" not in redacted
    assert "sk_test_xyz123" not in redacted


def test_protected_routes_and_webhooks_reject_before_db(client: TestClient) -> None:
    for method, path, body in (
        ("GET", "/api/v1/users/me", None),
        ("GET", "/api/v1/workspaces", None),
        ("POST", "/api/v1/invitations/accept", {"token": "x" * 32}),
    ):
        response = client.request(method, path, json=body)
        assert response.status_code == 401
        assert response.json()["code"] == "AUTH_MISSING"

    webhook_resp = client.post("/api/v1/webhooks/clerk", content=b'{"type":"user.created"}')
    assert webhook_resp.status_code == 503
    assert webhook_resp.json()["code"] == "CLERK_WEBHOOK_UNCONFIGURED"
