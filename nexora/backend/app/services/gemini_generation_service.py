"""Server-side Google Gemini text, JSON, and streaming generation via Interactions API.

Uses ``client.interactions.create(...)`` exclusively with Python SDK ``snake_case``
arguments, stateless ``store=False`` by default, zero deprecated sampling parameters
(``temperature``, ``top_p``, ``top_k``, ``thinking_budget``), strict model-tier routing
(no silent fallback from ``gemini-4-neon`` to ``gemini-helium``), and deterministic
error normalization.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from app.core.config import Settings
from app.services.base import BaseService
from app.services.gemini_core import (
    GeminiServiceError,
    ModelTier,
    ThinkingLevel,
    assert_interactions_support,
    classify_gemini_error,
    create_gemini_client,
    execute_with_retry,
    resolve_model_for_tier,
    validate_thinking_level,
)


@dataclass(frozen=True)
class GeminiTextResult:
    """Normalized response returned by Interactions API text generation."""

    text: str
    model: str
    interaction_id: str | None
    latency_ms: int


@dataclass(frozen=True)
class GeminiJsonResult:
    """Normalized response returned by structured JSON Interactions API generation."""

    data: Any
    raw_text: str
    model: str
    interaction_id: str | None
    latency_ms: int


def _read_field(obj: Any, name: str) -> Any:
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def extract_interaction_text(interaction: Any) -> str:
    """Extract output text safely from an Interaction via ``output_text`` or ``steps``.

    ``google-genai==2.34.0`` ``Interaction`` responses do not expose ``output_text``,
    so when ``output_text`` is absent or ``None`` we combine ``text`` content parts from
    all ``model_output`` entries in ``interaction.steps``.
    """
    output_text = _read_field(interaction, "output_text")
    if isinstance(output_text, str):
        return output_text
    if output_text is not None:
        return str(output_text)

    steps = _read_field(interaction, "steps")
    if not isinstance(steps, (list, tuple)):
        return ""

    parts: list[str] = []
    for step in steps:
        if _read_field(step, "type") != "model_output":
            continue
        content = _read_field(step, "content")
        if not isinstance(content, (list, tuple)):
            continue
        for item in content:
            if _read_field(item, "type") != "text":
                continue
            text = _read_field(item, "text")
            if isinstance(text, str) and text:
                parts.append(text)
    return "".join(parts)


def extract_stream_text_delta(event: Any) -> str | None:
    """Extract text content from an Interactions API ``step.delta`` event, if present."""
    event_type = getattr(event, "event_type", None)
    if event_type is None and isinstance(event, dict):
        event_type = event.get("event_type")
    if event_type != "step.delta":
        return None

    delta = getattr(event, "delta", None)
    if delta is None and isinstance(event, dict):
        delta = event.get("delta")
    if delta is None:
        return None

    delta_type = getattr(delta, "type", None)
    if delta_type is None and isinstance(delta, dict):
        delta_type = delta.get("type")
    if delta_type != "text":
        return None

    text = getattr(delta, "text", None)
    if text is None and isinstance(delta, dict):
        text = delta.get("text")
    if isinstance(text, str) and text:
        return text
    return None


def build_interactions_kwargs(
    *,
    model: str,
    user_input: str,
    system_instruction: str | None = None,
    thinking_level: str | None = None,
    response_schema: dict[str, Any] | None = None,
    force_json: bool = False,
    stream: bool = False,
    store: bool = False,
    seed: int | None = None,
) -> dict[str, Any]:
    """Build exact ``snake_case`` keyword arguments for ``client.interactions.create``."""
    kwargs: dict[str, Any] = {
        "model": model,
        "input": user_input,
        "store": store,
    }
    if stream:
        kwargs["stream"] = True
    if system_instruction:
        kwargs["system_instruction"] = system_instruction

    generation_config: dict[str, Any] = {}
    if thinking_level is not None:
        generation_config["thinking_level"] = thinking_level
    if seed is not None:
        generation_config["seed"] = seed
    if generation_config:
        kwargs["generation_config"] = generation_config

    if response_schema is not None:
        kwargs["response_format"] = {
            "type": "text",
            "mime_type": "application/json",
            "schema": response_schema,
        }
    elif force_json:
        kwargs["response_format"] = {
            "type": "text",
            "mime_type": "application/json",
        }

    return kwargs


class GeminiGenerationService(BaseService):
    """Unified Interactions API wrapper for ``gemini-helium`` and opt-in ``gemini-4-neon``."""

    def __init__(
        self,
        settings: Settings | None = None,
        client: Any | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        super().__init__(settings)
        self._client_override = client
        self._sleep_fn = sleep_fn

    def _get_interactions_api(self) -> Any:
        client = (
            self._client_override
            if self._client_override is not None
            else create_gemini_client(
                self.settings,
                timeout_seconds=self.settings.gemini_generation_timeout_seconds,
            )
        )
        return assert_interactions_support(client)

    def _validate_prompt(self, prompt: str) -> str:
        cleaned = prompt.strip()
        if not cleaned:
            raise GeminiServiceError(
                "Prompt text cannot be empty.",
                code="GEMINI_INVALID_INPUT",
                status_code=400,
                retryable=False,
            )
        if len(cleaned) > self.settings.gemini_max_prompt_chars:
            raise GeminiServiceError(
                f"Prompt exceeds maximum allowed length of "
                f"{self.settings.gemini_max_prompt_chars} characters.",
                code="GEMINI_INVALID_INPUT",
                status_code=400,
                retryable=False,
            )
        return cleaned

    def _resolve_model_and_thinking(
        self,
        *,
        tier: ModelTier,
        thinking_level: ThinkingLevel | None,
    ) -> tuple[str, str | None]:
        model = resolve_model_for_tier(self.settings, tier)
        effective_level = thinking_level
        from_global_default = False
        if effective_level is None and self.settings.gemini_default_thinking_level is not None:
            effective_level = self.settings.gemini_default_thinking_level
            from_global_default = True
        try:
            validated = validate_thinking_level(model, effective_level)
        except GeminiServiceError as exc:
            if from_global_default:
                raise GeminiServiceError(
                    f"Configured GEMINI_DEFAULT_THINKING_LEVEL '{effective_level}' is not "
                    f"supported by model '{model}'. Pass an explicit compatible thinking_level "
                    f"or unset GEMINI_DEFAULT_THINKING_LEVEL.",
                    code=exc.code,
                    status_code=exc.status_code,
                    retryable=False,
                ) from exc
            raise
        return model, validated

    def generate_text(
        self,
        prompt: str,
        *,
        system_instruction: str | None = None,
        tier: ModelTier = "default",
        thinking_level: ThinkingLevel | None = None,
        store: bool = False,
        seed: int | None = None,
    ) -> GeminiTextResult:
        """Execute a single-turn Interactions API request and return verified output text."""
        cleaned_prompt = self._validate_prompt(prompt)
        model, validated_level = self._resolve_model_and_thinking(
            tier=tier,
            thinking_level=thinking_level,
        )
        interactions = self._get_interactions_api()
        kwargs = build_interactions_kwargs(
            model=model,
            user_input=cleaned_prompt,
            system_instruction=system_instruction,
            thinking_level=validated_level,
            store=store,
            seed=seed,
        )

        started = time.perf_counter()
        interaction = execute_with_retry(
            lambda: interactions.create(**kwargs),
            max_retries=self.settings.gemini_generation_max_retries,
            base_delay_seconds=self.settings.gemini_retry_base_delay_seconds,
            max_delay_seconds=self.settings.gemini_retry_max_delay_seconds,
            error_mapper=lambda exc: classify_gemini_error(
                exc,
                model=model,
                operation="Gemini Interactions API",
            ),
            sleep_fn=self._sleep_fn,
        )
        latency_ms = max(0, int((time.perf_counter() - started) * 1000))

        text = extract_interaction_text(interaction).strip()
        if not text:
            raise GeminiServiceError(
                f"Gemini model '{model}' returned an empty response.",
                code="GEMINI_INVALID_OUTPUT",
                status_code=502,
                retryable=False,
            )

        interaction_id = getattr(interaction, "id", None)
        return GeminiTextResult(
            text=text,
            model=model,
            interaction_id=str(interaction_id) if interaction_id else None,
            latency_ms=latency_ms,
        )

    def generate_json(
        self,
        prompt: str,
        *,
        schema: dict[str, Any] | None = None,
        system_instruction: str | None = None,
        tier: ModelTier = "default",
        thinking_level: ThinkingLevel | None = None,
        store: bool = False,
        seed: int | None = None,
    ) -> GeminiJsonResult:
        """Execute a structured JSON request via ``response_format`` and parse strictly."""
        cleaned_prompt = self._validate_prompt(prompt)
        model, validated_level = self._resolve_model_and_thinking(
            tier=tier,
            thinking_level=thinking_level,
        )
        if schema is not None:
            if not isinstance(schema, dict) or not schema.get("type"):
                raise GeminiServiceError(
                    "JSON response schema must be a valid JSON Schema object.",
                    code="GEMINI_INVALID_INPUT",
                    status_code=400,
                    retryable=False,
                )
            if schema.get("type") == "object" and not schema.get("properties"):
                raise GeminiServiceError(
                    "Object JSON response schema must define non-empty properties.",
                    code="GEMINI_INVALID_INPUT",
                    status_code=400,
                    retryable=False,
                )

        interactions = self._get_interactions_api()
        kwargs = build_interactions_kwargs(
            model=model,
            user_input=cleaned_prompt,
            system_instruction=system_instruction,
            thinking_level=validated_level,
            response_schema=schema,
            force_json=True,
            store=store,
            seed=seed,
        )

        started = time.perf_counter()
        interaction = execute_with_retry(
            lambda: interactions.create(**kwargs),
            max_retries=self.settings.gemini_generation_max_retries,
            base_delay_seconds=self.settings.gemini_retry_base_delay_seconds,
            max_delay_seconds=self.settings.gemini_retry_max_delay_seconds,
            error_mapper=lambda exc: classify_gemini_error(
                exc,
                model=model,
                operation="Gemini Interactions API",
            ),
            sleep_fn=self._sleep_fn,
        )
        latency_ms = max(0, int((time.perf_counter() - started) * 1000))

        raw_text = extract_interaction_text(interaction).strip()
        if not raw_text:
            raise GeminiServiceError(
                f"Gemini model '{model}' returned an empty JSON response.",
                code="GEMINI_INVALID_OUTPUT",
                status_code=502,
                retryable=False,
            )

        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise GeminiServiceError(
                f"Gemini model '{model}' returned malformed JSON output.",
                code="GEMINI_INVALID_OUTPUT",
                status_code=502,
                retryable=False,
            ) from exc

        interaction_id = getattr(interaction, "id", None)
        return GeminiJsonResult(
            data=parsed,
            raw_text=raw_text,
            model=model,
            interaction_id=str(interaction_id) if interaction_id else None,
            latency_ms=latency_ms,
        )

    def stream_text(
        self,
        prompt: str,
        *,
        system_instruction: str | None = None,
        tier: ModelTier = "default",
        thinking_level: ThinkingLevel | None = None,
        store: bool = False,
        seed: int | None = None,
    ) -> Iterator[str]:
        """Yield incremental text deltas from Interactions API ``step.delta`` SSE events."""
        cleaned_prompt = self._validate_prompt(prompt)
        model, validated_level = self._resolve_model_and_thinking(
            tier=tier,
            thinking_level=thinking_level,
        )
        interactions = self._get_interactions_api()
        kwargs = build_interactions_kwargs(
            model=model,
            user_input=cleaned_prompt,
            system_instruction=system_instruction,
            thinking_level=validated_level,
            stream=True,
            store=store,
            seed=seed,
        )

        try:
            stream = interactions.create(**kwargs)
            for event in stream:
                delta_text = extract_stream_text_delta(event)
                if delta_text:
                    yield delta_text
        except GeminiServiceError:
            raise
        except Exception as exc:
            raise classify_gemini_error(
                exc,
                model=model,
                operation="Gemini Interactions API stream",
            ) from exc
