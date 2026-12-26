"""Production startup guardrails invoked inside FastAPI lifespan (Phase 17 M5).

Enforced strictly when ``settings.app_env == "production"`` so development, staging,
and unit tests constructing ``Settings(app_env="production")`` remain compatible while
real production processes fail fast before starting sweepers or accepting HTTP traffic.

Security invariant: error messages emit setting names and sanitized rule reasons only —
never secret values, tokens, credentials, or raw key material.
"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlparse

from app.core.client_ip import parse_trusted_proxy_cidrs
from app.core.config import Settings, _is_real_secret

_LOOPBACK_HOSTNAMES = frozenset({"localhost", "ip6-localhost"})
_PLACEHOLDER_MARKERS = (
    "replace_with",
    "your-instance",
    "your_clerk",
    "example.invalid",
)


def _contains_placeholder_marker(raw_value: str) -> bool:
    lowered = raw_value.strip().lower()
    return any(marker in lowered for marker in _PLACEHOLDER_MARKERS)


def _is_localhost_or_loopback(hostname: str) -> bool:
    host = hostname.strip().lower().rstrip(".")
    if not host:
        return True
    if host in _LOOPBACK_HOSTNAMES or host.endswith(".localhost"):
        return True
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_unspecified


def _validate_prod_https_url(
    raw_value: str,
    *,
    setting_name: str,
    allow_path: bool,
) -> str | None:
    cleaned = raw_value.strip()
    if not cleaned:
        return f"{setting_name} must not be empty."
    if any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        return f"{setting_name} contains disallowed whitespace or control characters."
    parsed = urlparse(cleaned)
    if parsed.scheme != "https":
        return f"{setting_name} must use https:// in production."
    if not parsed.hostname:
        return f"{setting_name} must include a valid hostname."
    if parsed.username or parsed.password:
        return f"{setting_name} must not embed credentials."
    if parsed.query or parsed.fragment or parsed.params:
        return f"{setting_name} must not include query parameters or fragments."
    if not allow_path and parsed.path not in ("", "/"):
        return f"{setting_name} must be an origin without a path."
    if _is_localhost_or_loopback(parsed.hostname):
        return f"{setting_name} must not use localhost or loopback hosts in production."
    return None


def validate_production_startup(settings: Settings) -> None:
    """Validate mandatory production invariants before serving HTTP traffic.

    No-op outside ``app_env == "production"`` so ``development``, ``staging``, and
    ``test`` environments continue allowing localhost HTTP origins and omitted issuer.
    """
    if settings.app_env != "production":
        return

    errors: list[str] = []

    # 1. CLERK_ISSUER must be present, non-placeholder, HTTPS, and non-localhost.
    issuer = (settings.clerk_issuer or "").strip()
    if not issuer:
        errors.append("CLERK_ISSUER is required in production.")
    elif _contains_placeholder_marker(issuer):
        errors.append("CLERK_ISSUER must be a real, non-placeholder HTTPS URL in production.")
    else:
        issuer_err = _validate_prod_https_url(
            issuer,
            setting_name="CLERK_ISSUER",
            allow_path=True,
        )
        if issuer_err is not None:
            errors.append(issuer_err)

    # 2. Every CLERK_AUTHORIZED_PARTIES entry must be non-placeholder, HTTPS, and non-localhost.
    azp_list = settings.clerk_authorized_party_list
    if not azp_list:
        errors.append("CLERK_AUTHORIZED_PARTIES must specify at least one HTTPS origin.")
    else:
        for origin in azp_list:
            if _contains_placeholder_marker(origin):
                errors.append(
                    "CLERK_AUTHORIZED_PARTIES must contain real, non-placeholder HTTPS origins."
                )
                break
            origin_err = _validate_prod_https_url(
                origin,
                setting_name="CLERK_AUTHORIZED_PARTIES",
                allow_path=False,
            )
            if origin_err is not None:
                errors.append(origin_err)
                break

    # 3. Every CORS_ORIGINS entry must be non-placeholder, HTTPS, and non-localhost.
    cors_list = settings.cors_origin_list
    if not cors_list:
        errors.append("CORS_ORIGINS must specify at least one HTTPS origin.")
    else:
        for origin in cors_list:
            if "*" in origin:
                errors.append("CORS_ORIGINS must not contain wildcard origins.")
                break
            if _contains_placeholder_marker(origin):
                errors.append("CORS_ORIGINS must contain real, non-placeholder HTTPS origins.")
                break
            origin_err = _validate_prod_https_url(
                origin,
                setting_name="CORS_ORIGINS",
                allow_path=False,
            )
            if origin_err is not None:
                errors.append(origin_err)
                break

    # 4. Re-verify HMAC secret strength without ever echoing secret material or raw length.
    hmac_secret = settings.rate_limit_hmac_secret
    if hmac_secret is None or not _is_real_secret(hmac_secret):
        errors.append("RATE_LIMIT_HMAC_SECRET is required and must be non-placeholder.")
    elif len(hmac_secret.get_secret_value().strip().encode("utf-8")) < 32:
        errors.append("RATE_LIMIT_HMAC_SECRET must be at least 32 bytes (256 bits).")

    # 5. Re-verify trusted proxy CIDRs (rejects invalid syntax and any /0 wildcard network).
    try:
        parse_trusted_proxy_cidrs(settings.trusted_proxy_cidrs)
    except ValueError:
        errors.append("TRUSTED_PROXY_CIDRS contains an invalid or wildcard CIDR.")

    # 6. Production requires shared PostgreSQL rate limiting for multi-replica parity.
    if settings.rate_limit_backend != "postgres":
        errors.append(
            "RATE_LIMIT_BACKEND must be 'postgres' in production for multi-replica enforcement."
        )

    if errors:
        raise RuntimeError("Production startup rejected: " + " ".join(errors))
