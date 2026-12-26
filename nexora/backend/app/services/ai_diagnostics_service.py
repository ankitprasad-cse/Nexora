"""Authenticated Gemini readiness status and OWNER-gated opt-in live probe service.

Note on probe rate limiting:
No shared/distributed rate-limit store (Redis, etc.) exists in Nexora yet.
``PerProcessProbeCooldown`` is explicitly **per-process (single-worker)** only and must
NOT be treated as deployment-wide protection across multiple Uvicorn workers or replicas.
"""

from __future__ import annotations

import threading
import time
import uuid
from datetime import UTC, datetime

from app.core.config import Settings
from app.schemas.ai import (
    GeminiProbeResponse,
    GeminiProbeTargetResult,
    GeminiStatusResponse,
)
from app.services.base import BaseService
from app.services.embedding_service import GeminiEmbeddingService
from app.services.gemini_core import (
    GeminiServiceError,
    ensure_gemini_configured,
    inspect_gemini_sdk,
)
from app.services.gemini_generation_service import GeminiGenerationService

_PROBE_PROMPT = "Reply with the single word OK."
_PROBE_QUERY = "Nexora connectivity verification query."


class PerProcessProbeCooldown:
    """Thread-safe per-process cooldown tracker (single-worker scope only)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_run: dict[tuple[uuid.UUID, uuid.UUID], float] = {}

    def check_and_mark(
        self,
        *,
        workspace_id: uuid.UUID,
        user_id: uuid.UUID,
        cooldown_seconds: int,
        now_monotonic: float | None = None,
    ) -> None:
        if cooldown_seconds <= 0:
            return
        now = time.monotonic() if now_monotonic is None else now_monotonic
        key = (workspace_id, user_id)
        with self._lock:
            expired_keys = [
                existing_key
                for existing_key, last_ts in self._last_run.items()
                if (now - last_ts) >= cooldown_seconds
            ]
            for existing_key in expired_keys:
                del self._last_run[existing_key]

            last = self._last_run.get(key)
            if last is not None:
                remaining = cooldown_seconds - (now - last)
                if remaining > 0:
                    wait_sec = max(1, int(remaining + 0.999))
                    raise GeminiServiceError(
                        f"Probe cooldown active for this server worker. Retry in {wait_sec}s.",
                        code="GEMINI_RATE_LIMITED",
                        status_code=429,
                        retryable=True,
                    )
            self._last_run[key] = now

    def reset(self) -> None:
        with self._lock:
            self._last_run.clear()


_default_probe_cooldown = PerProcessProbeCooldown()


class AiDiagnosticsService(BaseService):
    """Provides honest Gemini configuration posture and independent opt-in live probes."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        generation_service: GeminiGenerationService | None = None,
        embedding_service: GeminiEmbeddingService | None = None,
        cooldown_tracker: PerProcessProbeCooldown | None = None,
    ) -> None:
        super().__init__(settings)
        self.generation = generation_service or GeminiGenerationService(settings=self.settings)
        self.embeddings = embedding_service or GeminiEmbeddingService(settings=self.settings)
        self.cooldown = cooldown_tracker or _default_probe_cooldown

    def get_status(self) -> GeminiStatusResponse:
        """Return read-only status without external calls or inferred Neon entitlement."""
        configured = self.settings.is_gemini_configured
        sdk = inspect_gemini_sdk()
        model_posture = "configured_unverified" if configured else "unconfigured"
        return GeminiStatusResponse(
            configured=configured,
            default_model=self.settings.gemini_generation_model,
            default_model_status=model_posture,  # type: ignore[arg-type]
            complex_model=self.settings.gemini_complex_model,
            complex_model_status=model_posture,  # type: ignore[arg-type]
            complex_model_policy="explicit_opt_in",
            embedding_model=self.settings.gemini_embedding_model,
            embedding_dimensions=self.settings.embedding_dimensions,
            store_default=False,
            sdk_version=sdk.installed_version,
            sdk_recommended_baseline=">=2.34.0,<3.0.0",
            sdk_meets_baseline=sdk.meets_recommended_baseline,
            sdk_supports_interactions=sdk.supports_interactions,
            probe_cooldown_seconds=self.settings.gemini_probe_cooldown_seconds,
            probe_rate_limit_scope="per_process",
            checked_at=datetime.now(UTC),
        )

    def _probe_generation_target(
        self,
        *,
        target: str,
        tier: str,
        model: str,
    ) -> GeminiProbeTargetResult:
        try:
            res = self.generation.generate_text(
                _PROBE_PROMPT,
                system_instruction="Respond concisely with OK.",
                tier=tier,  # type: ignore[arg-type]
                store=False,
            )
            return GeminiProbeTargetResult(
                target=target,  # type: ignore[arg-type]
                model=res.model,
                status="verified",
                latency_ms=res.latency_ms,
                message="Live Interactions API probe succeeded.",
            )
        except GeminiServiceError as exc:
            return GeminiProbeTargetResult(
                target=target,  # type: ignore[arg-type]
                model=model,
                status="failed",
                error_code=exc.code,
                http_status=exc.status_code,
                message=exc.message,
            )

    def _probe_embedding_target(self) -> GeminiProbeTargetResult:
        started = time.perf_counter()
        try:
            vector = self.embeddings.embed_query(_PROBE_QUERY)
            latency_ms = max(0, int((time.perf_counter() - started) * 1000))
            return GeminiProbeTargetResult(
                target="embedding",
                model=self.settings.gemini_embedding_model,
                status="verified",
                latency_ms=latency_ms,
                verified_dimensions=len(vector),
                message=f"Verified L2-normalized {len(vector)}-dim query embedding.",
            )
        except GeminiServiceError as exc:
            return GeminiProbeTargetResult(
                target="embedding",
                model=self.settings.gemini_embedding_model,
                status="failed",
                error_code=exc.code,
                http_status=exc.status_code,
                message=exc.message,
            )

    def run_probe(
        self,
        *,
        workspace_id: uuid.UUID,
        user_id: uuid.UUID,
        include_complex_model: bool = False,
        include_embedding: bool = True,
    ) -> GeminiProbeResponse:
        """Run independent live connectivity probes behind OWNER RBAC + per-process cooldown."""
        ensure_gemini_configured(self.settings)
        self.cooldown.check_and_mark(
            workspace_id=workspace_id,
            user_id=user_id,
            cooldown_seconds=self.settings.gemini_probe_cooldown_seconds,
        )

        results: list[GeminiProbeTargetResult] = [
            self._probe_generation_target(
                target="default_generation",
                tier="default",
                model=self.settings.gemini_generation_model,
            )
        ]

        if include_embedding:
            results.append(self._probe_embedding_target())
        else:
            results.append(
                GeminiProbeTargetResult(
                    target="embedding",
                    model=self.settings.gemini_embedding_model,
                    status="skipped",
                    message="Skipped by request.",
                )
            )

        if include_complex_model:
            # Never infer Neon availability from Helium's outcome; run its own explicit probe.
            results.append(
                self._probe_generation_target(
                    target="complex_generation",
                    tier="complex",
                    model=self.settings.gemini_complex_model,
                )
            )
        else:
            results.append(
                GeminiProbeTargetResult(
                    target="complex_generation",
                    model=self.settings.gemini_complex_model,
                    status="skipped",
                    message="Opt-in probe not requested (configured, unverified).",
                )
            )

        return GeminiProbeResponse(
            workspace_id=str(workspace_id),
            probe_rate_limit_scope="per_process",
            cooldown_seconds=self.settings.gemini_probe_cooldown_seconds,
            probed_at=datetime.now(UTC),
            results=results,
        )
