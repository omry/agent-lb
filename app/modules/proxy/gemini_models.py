from __future__ import annotations

from collections.abc import Callable
from typing import Any

from app.core.model_aliases import model_is_visible
from app.core.providers.gemini_models import (
    GEMINI_DEFAULT_EFFORT,
    GEMINI_FLASH_LITE_MODEL,
    GEMINI_HELIUM_MODEL,
    GEMINI_HYDROGEN_MODEL,
    GEMINI_HYDROGEN_SONAR_MODEL,
    GEMINI_MODEL_REGISTRY,
    GEMINI_NEON_MODEL,
    GeminiModel,
)

GEMINI_INPUT_TOKEN_LIMIT = 1_048_576
GEMINI_OUTPUT_TOKEN_LIMIT = 65_536
ANTIGRAVITY_NEON_CHECKPOINT_TOKENS = 200_000
ANTIGRAVITY_NEON_CONTEXT_TOKENS = ANTIGRAVITY_NEON_CHECKPOINT_TOKENS + GEMINI_OUTPUT_TOKEN_LIMIT
GEMINI_METHODS = ("generateContent", "streamGenerateContent")
_DISPLAY_NAMES = {
    GEMINI_NEON_MODEL: "Gemini 4 Neon",
    GEMINI_HELIUM_MODEL: "Gemini 4 Helium",
    GEMINI_HYDROGEN_MODEL: "Gemini 4 Hydrogen",
    GEMINI_FLASH_LITE_MODEL: "Gemini 3.5 Flash Lite",
    GEMINI_HYDROGEN_SONAR_MODEL: "Gemini 4 Hydrogen Sonar",
}


def humanize_gemini_model_name(model_id: str) -> str:
    return " ".join(part.capitalize() if part.isalpha() else part for part in model_id.split("-") if part)


def gemini_display_name(model: GeminiModel) -> str:
    base_name = (
        model.display_name or _DISPLAY_NAMES.get(model.canonical_model) or humanize_gemini_model_name(model.canonical_model)
    )
    if model.effort is not None and not model.auxiliary:
        return f"{base_name} ({model.effort})"
    return base_name


def model_visible(model: GeminiModel) -> bool:
    return model_is_visible(model.model_id) and model_is_visible(model.canonical_model)


def model_resource(model: GeminiModel, *, antigravity: bool = False) -> dict[str, Any]:
    base_name = (
        model.display_name or _DISPLAY_NAMES.get(model.canonical_model) or humanize_gemini_model_name(model.canonical_model)
    )
    display_name = gemini_display_name(model)
    description = model.description or f"{base_name} served through agent-lb"
    input_limit = (
        ANTIGRAVITY_NEON_CONTEXT_TOKENS
        if antigravity and not model.auxiliary
        else (model.input_token_limit or GEMINI_INPUT_TOKEN_LIMIT)
    )
    output_limit = model.output_token_limit or GEMINI_OUTPUT_TOKEN_LIMIT
    return {
        "name": f"models/{model.model_id}",
        "baseModelId": model.canonical_model,
        "version": "001",
        "displayName": display_name,
        "description": description,
        "inputTokenLimit": input_limit,
        "outputTokenLimit": output_limit,
        "supportedGenerationMethods": list(GEMINI_METHODS),
        "thinking": model.supports_thinking,
    }


def antigravity_catalog(models: list[GeminiModel]) -> list[GeminiModel]:
    listed = [model for model in models if model.auxiliary or model.effort is not None]
    bases = list(dict.fromkeys(model.canonical_model for model in listed))
    return sorted(listed, key=lambda model: (bases.index(model.canonical_model), model.effort != GEMINI_DEFAULT_EFFORT))


def models_page(
    page_size: int | None, start: int, allowed: Callable[[GeminiModel], bool], *, antigravity: bool = False
) -> dict[str, Any]:
    choices = [model for model in GEMINI_MODEL_REGISTRY.models if model_visible(model) and allowed(model)]
    if antigravity:
        choices = antigravity_catalog(choices)
    size = page_size if page_size and page_size > 0 else 50
    end = min(start + size, len(choices))
    page: dict[str, Any] = {
        "models": [model_resource(choice, antigravity=antigravity) for choice in choices[start:end]]
    }
    if end < len(choices):
        page["nextPageToken"] = str(end)
    return page
