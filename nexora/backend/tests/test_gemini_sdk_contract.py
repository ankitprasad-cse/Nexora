"""Pinned google-genai SDK contract tests (run locally inside backend/.venv).

Non-live tests inspect the real installed ``google-genai>=2.34.0,<3.0.0`` SDK package,
``client.interactions.create`` signatures/overloads, ``thinking_level`` definitions,
``response_format`` JSON schema types, streaming ``step.delta`` event models, and the
``Interaction.output_text`` property contract without making any network calls.

Set ``NEXORA_RUN_LIVE_GEMINI_TESTS=1`` (plus ``GEMINI_API_KEY``) to also execute live
``gemini-helium`` and ``gemini-embedding-2`` smoke assertions.
"""

from __future__ import annotations

import enum
import importlib
import inspect
import os
import types
import typing
from typing import Any, Literal, get_args, get_origin

import pytest

from app.core.config import Settings
from app.services.embedding_service import GeminiEmbeddingService
from app.services.gemini_core import MODEL_THINKING_LEVELS, inspect_gemini_sdk
from app.services.gemini_generation_service import (
    GeminiGenerationService,
    build_interactions_kwargs,
    extract_interaction_text,
    extract_stream_text_delta,
)

_INTERACTIONS_TYPE_MODULES = (
    "google.genai.interactions",
    "google.genai._interactions.types",
    "google.genai._gaos.types.interactions",
    "google.genai.types",
)


def _import_interactions_modules() -> list[Any]:
    modules: list[Any] = []
    for name in _INTERACTIONS_TYPE_MODULES:
        try:
            modules.append(importlib.import_module(name))
        except ImportError:
            continue
    return modules


def _get_create_callables(client: Any) -> list[Any]:
    create_unbound = type(client.interactions).create
    overloads = list(typing.get_overloads(create_unbound))
    return overloads or [client.interactions.create]


def _safe_type_hints(target: Any) -> dict[str, Any]:
    try:
        return typing.get_type_hints(target)
    except Exception:
        return dict(getattr(target, "__annotations__", {}) or {})


def _iter_type_nodes(annotation: Any, _seen: set[int] | None = None) -> list[Any]:
    seen = _seen if _seen is not None else set()
    node_id = id(annotation)
    if node_id in seen or annotation is None:
        return []
    seen.add(node_id)

    nodes = [annotation]
    origin = get_origin(annotation)
    if origin is not None:
        for arg in get_args(annotation):
            nodes.extend(_iter_type_nodes(arg, seen))
    return nodes


def _extract_string_values(annotation: Any) -> set[str]:
    values: set[str] = set()
    for node in _iter_type_nodes(annotation):
        if get_origin(node) is Literal:
            for arg in get_args(node):
                if isinstance(arg, str):
                    values.add(arg)
        elif isinstance(node, type) and issubclass(node, enum.Enum):
            for member in node:
                if isinstance(member.value, str):
                    values.add(member.value)
    return values


def _extract_fields(cls: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    model_fields = getattr(cls, "model_fields", None)
    if isinstance(model_fields, dict):
        for name, info in model_fields.items():
            fields[name] = getattr(info, "annotation", Any)
    annotations = getattr(cls, "__annotations__", None)
    if isinstance(annotations, dict):
        for name, ann in annotations.items():
            fields.setdefault(name, ann)
    return fields


def _find_named_sdk_type(modules: list[Any], names: tuple[str, ...]) -> list[Any]:
    found: list[Any] = []
    seen: set[int] = set()
    for mod in modules:
        for attr_name in names:
            obj = getattr(mod, attr_name, None)
            if obj is not None and id(obj) not in seen:
                seen.add(id(obj))
                found.append(obj)
    return found


def _make_contract_client() -> Any:
    genai = pytest.importorskip("google.genai")
    return genai.Client(api_key="contract-test-placeholder-not-sent")


def test_installed_sdk_meets_gemini4_interactions_baseline() -> None:
    pytest.importorskip("google.genai")
    status = inspect_gemini_sdk()
    assert status.installed_version is not None
    assert status.meets_recommended_baseline is True, (
        f"Expected google-genai>=2.34.0,<3.0.0, found {status.installed_version}"
    )
    assert status.supports_interactions is True


def test_interactions_create_accepts_snake_case_contract() -> None:
    client = _make_contract_client()
    sample_kwargs = build_interactions_kwargs(
        model="gemini-helium",
        user_input="ping",
        system_instruction="Respond OK.",
        thinking_level="low",
        response_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
        store=False,
    )
    expected_keys = set(sample_kwargs.keys())
    callables = _get_create_callables(client)

    checked_explicit_sig = False
    for fn in callables:
        sig = inspect.signature(fn)
        params = set(sig.parameters.keys())
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if not has_var_kw:
            checked_explicit_sig = True
            missing = sorted(expected_keys - params)
            assert not missing, f"Unexpected Interactions API parameters: {missing}"

    if not checked_explicit_sig:
        # Ensure at least the primary create callable is callable and exposes kwargs.
        sig = inspect.signature(client.interactions.create)
        assert "self" in sig.parameters or len(sig.parameters) > 0


def test_interactions_thinking_level_contract() -> None:
    client = _make_contract_client()
    modules = _import_interactions_modules()

    thinking_annotations: list[Any] = []
    # 1. Inspect generation_config parameter types from create overloads / signature.
    for fn in _get_create_callables(client):
        hints = _safe_type_hints(fn)
        gen_cfg_ann = hints.get("generation_config")
        for node in _iter_type_nodes(gen_cfg_ann):
            fields = _extract_fields(node)
            if "thinking_level" in fields:
                thinking_annotations.append(fields["thinking_level"])

    # 2. Fallback / supplement: inspect GenerationConfig / ThinkingLevel SDK definitions.
    for cls in _find_named_sdk_type(
        modules, ("GenerationConfig", "GenerationConfigParam", "InteractionGenerationConfig")
    ):
        fields = _extract_fields(cls)
        if "thinking_level" in fields:
            thinking_annotations.append(fields["thinking_level"])

    for enum_or_alias in _find_named_sdk_type(modules, ("ThinkingLevel", "ThinkingLevelParam")):
        thinking_annotations.append(enum_or_alias)

    assert thinking_annotations, (
        "Installed google-genai SDK does not expose generation_config.thinking_level "
        "in inspectable Interactions API types."
    )

    discovered_values: set[str] = set()
    for ann in thinking_annotations:
        discovered_values.update(_extract_string_values(ann))

    if discovered_values:
        normalized = {v.lower() for v in discovered_values}
        core_levels = {"low", "medium", "high"}
        assert core_levels.issubset(normalized), (
            f"SDK thinking_level values missing core levels: {sorted(core_levels - normalized)}"
        )
        # Ensure Nexora's allowed thinking levels are supported by the installed SDK.
        all_nexora_levels = set().union(*MODEL_THINKING_LEVELS.values())
        unsupported = sorted(all_nexora_levels - normalized)
        assert not unsupported, (
            f"MODEL_THINKING_LEVELS includes values absent from installed SDK: {unsupported}"
        )


def test_interactions_response_format_and_json_schema_contract() -> None:
    client = _make_contract_client()
    modules = _import_interactions_modules()

    response_format_candidates: list[Any] = []
    for fn in _get_create_callables(client):
        hints = _safe_type_hints(fn)
        rf_ann = hints.get("response_format")
        for node in _iter_type_nodes(rf_ann):
            response_format_candidates.append(node)

    response_format_candidates.extend(
        _find_named_sdk_type(
            modules,
            (
                "ResponseFormat",
                "ResponseFormatParam",
                "TextResponseFormat",
                "TextResponseFormatParam",
            ),
        )
    )

    structured_fields: dict[str, Any] = {}
    for candidate in response_format_candidates:
        fields = _extract_fields(candidate)
        if {"type", "mime_type"}.issubset(fields.keys()) or "schema" in fields:
            structured_fields.update(fields)

    assert structured_fields, (
        "Installed google-genai SDK does not expose structured response_format "
        "(type/mime_type/schema) definitions on the Interactions API."
    )

    sample = build_interactions_kwargs(
        model="gemini-helium",
        user_input="Return JSON",
        response_schema={
            "type": "object",
            "properties": {"ok": {"type": "boolean"}},
            "required": ["ok"],
        },
        force_json=True,
    )
    rf = sample["response_format"]
    assert rf["type"] == "text"
    assert rf["mime_type"] == "application/json"
    assert isinstance(rf["schema"], dict)
    assert rf["schema"]["type"] == "object"
    assert "properties" in rf["schema"]

    if "type" in structured_fields:
        allowed_types = {v.lower() for v in _extract_string_values(structured_fields["type"])}
        if allowed_types:
            assert "text" in allowed_types, f"Unexpected response_format.type: {allowed_types}"
    if "mime_type" in structured_fields:
        allowed_mimes = {v.lower() for v in _extract_string_values(structured_fields["mime_type"])}
        if allowed_mimes:
            assert "application/json" in allowed_mimes, (
                f"application/json missing from response_format.mime_type: {allowed_mimes}"
            )


def test_interactions_streaming_step_delta_contract() -> None:
    modules = _import_interactions_modules()
    step_delta_types = _find_named_sdk_type(
        modules,
        (
            "StepDelta",
            "InteractionStepDeltaEvent",
            "StepDeltaEvent",
            "InteractionSSEEvent",
            "InteractionSseEvent",
        ),
    )
    text_delta_types = _find_named_sdk_type(
        modules,
        ("TextDelta", "TextContentDelta", "StepTextDelta"),
    )

    # Verify delta event definitions where exposed by the installed SDK.
    found_step_delta_shape = False
    for candidate in step_delta_types:
        for node in _iter_type_nodes(candidate):
            fields = _extract_fields(node)
            if "event_type" in fields and "delta" in fields:
                ev_values = _extract_string_values(fields["event_type"])
                if not ev_values or "step.delta" in ev_values:
                    found_step_delta_shape = True

    found_text_delta_shape = False
    for candidate in text_delta_types:
        for node in _iter_type_nodes(candidate):
            fields = _extract_fields(node)
            if "type" in fields and "text" in fields:
                t_values = _extract_string_values(fields["type"])
                if not t_values or "text" in t_values:
                    found_text_delta_shape = True

    assert found_step_delta_shape or found_text_delta_shape, (
        "Could not locate step.delta / TextDelta definitions in installed google-genai SDK."
    )

    # Verify Nexora's extractor handles both dict and attribute-style SDK events.
    assert (
        extract_stream_text_delta(
            types.SimpleNamespace(
                event_type="step.delta",
                delta=types.SimpleNamespace(type="text", text="chunk"),
            )
        )
        == "chunk"
    )
    assert (
        extract_stream_text_delta(
            {"event_type": "step.delta", "delta": {"type": "thought", "text": "hidden"}}
        )
        is None
    )


def test_interaction_output_text_property_contract() -> None:
    client = _make_contract_client()
    modules = _import_interactions_modules()

    interaction_classes: list[Any] = []
    for fn in _get_create_callables(client):
        hints = _safe_type_hints(fn)
        ret = hints.get("return")
        for node in _iter_type_nodes(ret):
            if inspect.isclass(node) and node.__name__ == "Interaction":
                interaction_classes.append(node)

    for candidate in _find_named_sdk_type(modules, ("Interaction",)):
        if inspect.isclass(candidate) and candidate not in interaction_classes:
            interaction_classes.append(candidate)

    assert interaction_classes, "Could not locate Interaction class in installed google-genai SDK."

    has_output_text = [cls for cls in interaction_classes if hasattr(cls, "output_text")]
    has_steps = [
        cls
        for cls in interaction_classes
        if "steps" in _extract_fields(cls) or hasattr(cls, "steps")
    ]
    assert has_output_text or has_steps, (
        "Installed google-genai SDK Interaction class exposes neither output_text nor steps."
    )

    if has_output_text:
        descriptor = inspect.getattr_static(has_output_text[0], "output_text")
        assert not inspect.isfunction(descriptor) and not inspect.ismethod(descriptor), (
            "Interaction.output_text must be a property/attribute, not a callable method."
        )

    # Verify extractor supports output_text when present as well as google-genai 2.34.0 steps.
    assert extract_interaction_text(types.SimpleNamespace(output_text="hello")) == "hello"
    assert extract_interaction_text(types.SimpleNamespace(output_text=None)) == ""
    assert extract_interaction_text(types.SimpleNamespace(steps=[])) == ""
    assert extract_interaction_text(types.SimpleNamespace()) == ""
    assert (
        extract_interaction_text(
            types.SimpleNamespace(
                steps=[
                    types.SimpleNamespace(
                        type="thought",
                        content=[types.SimpleNamespace(type="text", text="hidden")],
                    ),
                    types.SimpleNamespace(
                        type="model_output",
                        content=[
                            types.SimpleNamespace(type="image", data="abc"),
                            types.SimpleNamespace(type="text", text="Hel"),
                        ],
                    ),
                    {
                        "type": "model_output",
                        "content": [{"type": "text", "text": "lo"}],
                    },
                ]
            )
        )
        == "Hello"
    )


@pytest.mark.skipif(
    os.getenv("NEXORA_RUN_LIVE_GEMINI_TESTS") != "1",
    reason="Live Gemini API tests run only when NEXORA_RUN_LIVE_GEMINI_TESTS=1.",
)
def test_live_gemini_helium_and_embedding_smoke() -> None:
    settings = Settings()
    assert settings.is_gemini_configured, "Set GEMINI_API_KEY in backend/.env."

    gen = GeminiGenerationService(settings=settings)
    text_res = gen.generate_text(
        "Reply with the single word OK.",
        system_instruction="Return only OK.",
        thinking_level="minimal",
        store=False,
    )
    assert "ok" in text_res.text.lower()

    json_res = gen.generate_json(
        'Return {"ok": true}.',
        schema={
            "type": "object",
            "properties": {"ok": {"type": "boolean"}},
            "required": ["ok"],
        },
        store=False,
    )
    assert json_res.data.get("ok") is True

    chunks = list(gen.stream_text("Count 1 to 3.", thinking_level="minimal", store=False))
    assert "".join(chunks).strip() != ""

    emb = GeminiEmbeddingService(settings=settings)
    vec = emb.embed_query("Nexora live smoke check")
    assert len(vec) == settings.embedding_dimensions
