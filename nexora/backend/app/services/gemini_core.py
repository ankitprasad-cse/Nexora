"""Shared server-side Google Gemini client, SDK checks, error mapping, and retry helpers.

All Gemini calls execute exclusively on the FastAPI backend using ``GEMINI_API_KEY`` wrapped
in ``SecretStr``. Upstream errors normalize deterministically to Nexora's JSON envelope so
callers never confuse upstream billing (402), entitlement/region (403), or API-key (502)
failures with Clerk user session errors (401) or workspace RBAC denials (403).
"""

from __future__ import annotations

import importlib.metadata
import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, TypeVar

from app.core.config import Settings
from app.core.exceptions import NexoraError

logger = logging.getLogger("nexora.gemini")

T = TypeVar("T")

ThinkingLevel = Literal["minimal", "low", "medium", "high"]
ModelTier = Literal["default", "complex"]

# Verified model-specific thinking_level allowlists (lowercase literals only).
# thinking_budget and deprecated sampling params (temperature, top_p, top_k) are never sent.
_HELIUM_THINKING_LEVELS: frozenset[str] = frozenset({"minimal", "low", "medium", "high"})
_NEON_THINKING_LEVELS: frozenset[str] = frozenset({"low", "medium", "high"})
_ARGON_CARBON_THINKING_LEVELS: frozenset[str] = frozenset({"low", "medium", "high"})

MODEL_THINKING_LEVELS: dict[str, frozenset[str]] = {
    "gemini-helium": _HELIUM_THINKING_LEVELS,
    "gemini-4-hydrogen": _HELIUM_THINKING_LEVELS,
    "gemini-4-neon": _NEON_THINKING_LEVELS,
    "gemini-4-argon": _ARGON_CARBON_THINKING_LEVELS,
    "gemini-4-carbon": _ARGON_CARBON_THINKING_LEVELS,
}

MIN_RECOMMENDED_GENAI_VERSION = (2, 34, 0)
MAX_EXCLUSIVE_GENAI_VERSION = (3, 0, 0)

GEMINI_ERROR_STATUS_CODES: dict[str, int] = {
    "GEMINI_INVALID_INPUT": 400,
    "GEMINI_INVALID_MODEL_TIER": 400,
    "GEMINI_INVALID_THINKING_LEVEL": 400,
    "GEMINI_PAID_MODEL_REQUIRED": 402,
    "GEMINI_REGION_RESTRICTED": 403,
    "GEMINI_ENTITLEMENT_REQUIRED": 403,
    "GEMINI_RATE_LIMITED": 429,
    "GEMINI_AUTH_FAILED": 502,
    "GEMINI_MODEL_NOT_FOUND": 502,
    "GEMINI_REQUEST_REJECTED": 502,
    "GEMINI_INVALID_OUTPUT": 502,
    "GEMINI_UPSTREAM_ERROR": 502,
    "GEMINI_UNCONFIGURED": 503,
    "GEMINI_SDK_OUTDATED": 503,
    "GEMINI_TRANSIENT_ERROR": 503,
}


def status_code_for_gemini_error_code(code: str, *, default: int = 502) -> int:
    """Return the deterministic HTTP status mapped to a Nexora Gemini error code."""
    return GEMINI_ERROR_STATUS_CODES.get(code, default)


class GeminiServiceError(NexoraError):
    """Normalized Gemini failure carrying a deterministic HTTP status and retryable flag."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        status_code: int,
        retryable: bool = False,
    ) -> None:
        super().__init__(message, code=code, status_code=status_code)
        self.retryable = retryable


@dataclass(frozen=True)
class GeminiSdkStatus:
    """Installed ``google-genai`` version and Interactions API compatibility summary."""

    installed_version: str | None
    meets_recommended_baseline: bool
    supports_interactions: bool


def _parse_version_tuple(version_str: str | None) -> tuple[int, int, int] | None:
    if not version_str:
        return None
    parts: list[int] = []
    for raw in version_str.strip().split(".")[:3]:
        digits = "".join(ch for ch in raw if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    if len(parts) < 2:
        return None
    while len(parts) < 3:
        parts.append(0)
    return (parts[0], parts[1], parts[2])


def inspect_gemini_sdk() -> GeminiSdkStatus:
    """Inspect the installed ``google-genai`` package without making any network call."""
    try:
        installed = importlib.metadata.version("google-genai")
    except importlib.metadata.PackageNotFoundError:
        return GeminiSdkStatus(
            installed_version=None,
            meets_recommended_baseline=False,
            supports_interactions=False,
        )

    parsed = _parse_version_tuple(installed)
    meets_baseline = bool(
        parsed is not None and MIN_RECOMMENDED_GENAI_VERSION <= parsed < MAX_EXCLUSIVE_GENAI_VERSION
    )

    supports_interactions = False
    try:
        from google.genai import Client  # type: ignore[import-not-found]

        supports_interactions = hasattr(Client, "interactions") or (
            hasattr(Client, "__annotations__") and "interactions" in Client.__annotations__
        )
    except Exception:
        supports_interactions = False

    return GeminiSdkStatus(
        installed_version=installed,
        meets_recommended_baseline=meets_baseline,
        supports_interactions=supports_interactions,
    )


def ensure_gemini_configured(settings: Settings) -> str:
    """Return stripped Gemini API key or fail honestly with HTTP 503 GEMINI_UNCONFIGURED."""
    if not settings.is_gemini_configured or settings.gemini_api_key is None:
        raise GeminiServiceError(
            "Google Gemini API is not configured. Set GEMINI_API_KEY in backend/.env.",
            code="GEMINI_UNCONFIGURED",
            status_code=503,
            retryable=False,
        )
    return settings.gemini_api_key.get_secret_value().strip()


def create_gemini_client(
    settings: Settings,
    *,
    timeout_seconds: int,
) -> Any:
    """Instantiate a server-side ``google.genai.Client`` with bounded HTTP timeout."""
    api_key = ensure_gemini_configured(settings)
    try:
        from google import genai  # type: ignore[import-not-found]
    except ImportError as exc:
        raise GeminiServiceError(
            "The google-genai Python SDK is not installed. Run pip install -r requirements.txt.",
            code="GEMINI_SDK_OUTDATED",
            status_code=503,
            retryable=False,
        ) from exc

    timeout_ms = max(1, int(timeout_seconds)) * 1000
    return genai.Client(
        api_key=api_key,
        http_options={"timeout": timeout_ms},
    )


def assert_interactions_support(client: Any) -> Any:
    """Verify the client exposes ``interactions.create``; never fall back silently."""
    interactions = getattr(client, "interactions", None)
    create_fn = getattr(interactions, "create", None)
    if interactions is None or not callable(create_fn):
        raise GeminiServiceError(
            "Installed google-genai SDK does not expose client.interactions.create(). "
            "Upgrade to google-genai>=2.34.0,<3.0.0.",
            code="GEMINI_SDK_OUTDATED",
            status_code=503,
            retryable=False,
        )
    return interactions


def resolve_model_for_tier(settings: Settings, tier: ModelTier = "default") -> str:
    """Resolve explicit model tier with zero silent fallback between Helium and Neon."""
    if tier == "default":
        return settings.gemini_generation_model
    if tier == "complex":
        return settings.gemini_complex_model
    raise GeminiServiceError(
        f"Unsupported Gemini model tier '{tier}'. Use 'default' or 'complex'.",
        code="GEMINI_INVALID_MODEL_TIER",
        status_code=400,
        retryable=False,
    )


def validate_thinking_level(model: str, thinking_level: ThinkingLevel | None) -> str | None:
    """Validate lowercase ``thinking_level`` against the target model's supported values."""
    if thinking_level is None:
        return None
    normalized = thinking_level.strip().lower()
    allowed = MODEL_THINKING_LEVELS.get(model.strip().lower())
    if allowed is not None and normalized not in allowed:
        raise GeminiServiceError(
            f"thinking_level '{normalized}' is not supported by model '{model}'.",
            code="GEMINI_INVALID_THINKING_LEVEL",
            status_code=400,
            retryable=False,
        )
    if allowed is None and normalized not in _HELIUM_THINKING_LEVELS:
        raise GeminiServiceError(
            f"Invalid thinking_level '{normalized}'.",
            code="GEMINI_INVALID_THINKING_LEVEL",
            status_code=400,
            retryable=False,
        )
    return normalized


def _extract_status_code(exc: Exception) -> int | None:
    for attr in ("status_code", "code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int):
            return val
    return None


def classify_gemini_error(
    exc: Exception,
    *,
    model: str | None = None,
    operation: str = "Gemini API",
) -> GeminiServiceError:
    """Map upstream SDK/HTTP errors to one deterministic Nexora error code and status.

    Never echoes secrets, raw payloads, or unredacted upstream stack traces.
    """
    if isinstance(exc, GeminiServiceError):
        return exc

    status_code = _extract_status_code(exc)
    text = str(exc).lower()
    model_hint = f" ({model})" if model else ""

    # 1. Explicit HTTP 402 -> ALWAYS billing / paid-model required (non-retryable).
    if status_code == 402:
        return GeminiServiceError(
            f"{operation}{model_hint} requires a paid Gemini API billing tier.",
            code="GEMINI_PAID_MODEL_REQUIRED",
            status_code=402,
            retryable=False,
        )

    # 2. Explicit HTTP 429 MUST take precedence over free-tier / paid-model heuristics
    # so free-tier quota or rate-limit responses classify deterministically as retryable 429.
    if status_code == 429:
        return GeminiServiceError(
            f"{operation}{model_hint} hit a rate limit or quota restriction.",
            code="GEMINI_RATE_LIMITED",
            status_code=429,
            retryable=True,
        )

    has_rate_limit_marker = any(
        marker in text
        for marker in ("resource_exhausted", "rate limit", "too many requests", "quota")
    )
    has_explicit_billing_marker = any(
        marker in text
        for marker in (
            "billing",
            "paid tier",
            "paid_tier",
            "paid plan",
            "requires a paid",
            "payment required",
            "paid-only",
            "upgrade to a paid",
        )
    )

    # 3. Genuine billing / paid-tier entitlement heuristics -> HTTP 402.
    # Only treat bare "free tier" as 402 when not paired with rate-limit/quota indicators.
    if has_explicit_billing_marker or ("free tier" in text and not has_rate_limit_marker):
        return GeminiServiceError(
            f"{operation}{model_hint} requires a paid Gemini API billing tier.",
            code="GEMINI_PAID_MODEL_REQUIRED",
            status_code=402,
            retryable=False,
        )

    # 4. Geographic / regional restriction -> HTTP 403.
    if any(
        marker in text
        for marker in (
            "user location is not supported",
            "location is not supported",
            "region",
            "not available in your country",
            "geo-restricted",
            "unsupported country",
        )
    ):
        return GeminiServiceError(
            f"{operation}{model_hint} is not available in the current region.",
            code="GEMINI_REGION_RESTRICTED",
            status_code=403,
            retryable=False,
        )

    # 5. Enterprise / allowlist / account entitlement -> HTTP 403.
    if any(
        marker in text
        for marker in (
            "enterprise",
            "allowlist",
            "not entitled",
            "access to model",
            "model access",
            "not enabled for your project",
            "not authorized to use",
        )
    ):
        return GeminiServiceError(
            f"{operation}{model_hint} is not enabled for this Gemini account or project.",
            code="GEMINI_ENTITLEMENT_REQUIRED",
            status_code=403,
            retryable=False,
        )

    # 6. Upstream API-key / auth rejection -> HTTP 502 (distinct from Clerk 401/403).
    if status_code in {401, 403} or any(
        marker in text
        for marker in (
            "api_key_invalid",
            "api key not valid",
            "invalid api key",
            "unauthenticated",
            "permission_denied",
        )
    ):
        return GeminiServiceError(
            "Gemini API credentials were rejected. Verify GEMINI_API_KEY in backend/.env.",
            code="GEMINI_AUTH_FAILED",
            status_code=502,
            retryable=False,
        )

    # 7. Model not found / unsupported endpoint -> HTTP 502.
    if status_code == 404 or "not_found" in text or "model not found" in text:
        return GeminiServiceError(
            f"{operation}{model_hint} was not found. Verify the configured Gemini model ID.",
            code="GEMINI_MODEL_NOT_FOUND",
            status_code=502,
            retryable=False,
        )

    # 8. Rate limiting / quota exhaustion heuristics -> HTTP 429 (retryable with backoff).
    if has_rate_limit_marker:
        return GeminiServiceError(
            f"{operation}{model_hint} hit a rate limit or quota restriction.",
            code="GEMINI_RATE_LIMITED",
            status_code=429,
            retryable=True,
        )

    # 9. Transient upstream/network errors -> HTTP 503 (retryable with backoff).
    if (
        status_code in {500, 502, 503, 504}
        or isinstance(exc, (TimeoutError, ConnectionError))
        or any(
            marker in text
            for marker in ("unavailable", "deadline_exceeded", "timed out", "timeout", "503", "504")
        )
    ):
        return GeminiServiceError(
            f"{operation}{model_hint} is temporarily unavailable or timed out.",
            code="GEMINI_TRANSIENT_ERROR",
            status_code=503,
            retryable=True,
        )

    # 10. Permanent client/request rejection -> HTTP 502.
    if status_code == 400 or "invalid_argument" in text:
        return GeminiServiceError(
            f"{operation}{model_hint} rejected the request parameters.",
            code="GEMINI_REQUEST_REJECTED",
            status_code=502,
            retryable=False,
        )

    logger.warning("%s failed (%s)", operation, type(exc).__name__)
    return GeminiServiceError(
        f"{operation}{model_hint} failed unexpectedly.",
        code="GEMINI_UPSTREAM_ERROR",
        status_code=502,
        retryable=False,
    )


def compute_transient_retry_delay(
    attempt: int,
    *,
    base_delay_seconds: float,
    max_delay_seconds: float,
    jitter_ratio: float = 0.2,
) -> float:
    """Compute bounded exponential backoff with small uniform positive jitter."""
    exp = max(0, attempt - 1)
    raw = min(float(max_delay_seconds), float(base_delay_seconds) * (2**exp))
    jitter = random.uniform(0.0, raw * jitter_ratio) if jitter_ratio > 0 else 0.0
    return min(float(max_delay_seconds), raw + jitter)


def execute_with_retry(
    fn: Callable[[], T],
    *,
    max_retries: int,
    base_delay_seconds: float,
    max_delay_seconds: float,
    error_mapper: Callable[[Exception], GeminiServiceError],
    sleep_fn: Callable[[float], None] = time.sleep,
) -> T:
    """Execute a Gemini operation retrying ONLY retryable upstream errors."""
    attempts = max(0, int(max_retries)) + 1
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except Exception as exc:
            mapped = error_mapper(exc)
            if not mapped.retryable or attempt >= attempts:
                raise mapped from exc
            delay = compute_transient_retry_delay(
                attempt,
                base_delay_seconds=base_delay_seconds,
                max_delay_seconds=max_delay_seconds,
            )
            logger.debug(
                "Retrying Gemini call after %s (attempt %d/%d, delay=%.2fs).",
                mapped.code,
                attempt,
                attempts,
                delay,
            )
            sleep_fn(delay)
    raise RuntimeError("Unreachable retry loop exit.")


def delimit_untrusted_context(label: str, content: str) -> str:
    """Wrap untrusted document or user excerpts so future RAG prompts isolate instructions."""
    safe_label = "".join(ch for ch in label if ch.isalnum() or ch in {"_", "-", " "}).strip()
    tag = safe_label or "source_excerpt"
    sanitized = content.replace("</untrusted_context>", "[/untrusted_context]")
    return f'<untrusted_context label="{tag}">\n{sanitized}\n</untrusted_context>'
