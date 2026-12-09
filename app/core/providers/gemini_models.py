from __future__ import annotations

import time
from collections.abc import Iterable
from dataclasses import dataclass

GEMINI_NEON_MODEL = "gemini-4-neon"
GEMINI_HYDROGEN_MODEL = "gemini-4-hydrogen"
GEMINI_PRIMARY_MODELS = (GEMINI_NEON_MODEL, GEMINI_HYDROGEN_MODEL)
GEMINI_FLASH_LITE_MODEL = "gemini-3.5-flash-lite"
GEMINI_HYDROGEN_SONAR_MODEL = "gemini-4-hydrogen-sonar"
GEMINI_EFFORT_LEVELS = ("low", "medium", "high", "xhigh")
GEMINI_DEFAULT_EFFORT = "medium"


@dataclass(frozen=True, slots=True)
class GeminiModel:
    model_id: str
    canonical_model: str
    effort: str | None
    display_name: str | None = None
    description: str | None = None
    input_token_limit: int | None = None
    output_token_limit: int | None = None
    supports_thinking: bool = True

    @property
    def auxiliary(self) -> bool:
        return self.canonical_model not in GEMINI_PRIMARY_MODELS


def _positive_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _non_empty_str(value: object) -> str | None:
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned:
            return cleaned
    return None


def parse_antigravity_gemini_models(payload: object) -> list[GeminiModel]:
    models = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(models, dict):
        return []
    parsed: list[GeminiModel] = []
    seen: set[str] = set()
    for raw_id, meta in models.items():
        if not isinstance(raw_id, str) or not isinstance(meta, dict):
            continue
        model_id = raw_id.strip().lower().removeprefix("models/")
        if not model_id.startswith("gemini-") or model_id in seen:
            continue
        if meta.get("isInternal") is True:
            continue
        seen.add(model_id)
        supports_thinking_raw = meta.get("supportsThinking")
        if not isinstance(supports_thinking_raw, bool):
            supports_thinking_raw = meta.get("thinking")
        supports_thinking = supports_thinking_raw if isinstance(supports_thinking_raw, bool) else True
        parsed.append(
            GeminiModel(
                model_id=model_id,
                canonical_model=model_id,
                effort=None,
                display_name=_non_empty_str(meta.get("displayName")),
                description=_non_empty_str(meta.get("description")),
                input_token_limit=_positive_int(meta.get("inputTokenLimit")) or _positive_int(meta.get("maxTokens")),
                output_token_limit=_positive_int(meta.get("outputTokenLimit"))
                or _positive_int(meta.get("maxOutputTokens")),
                supports_thinking=supports_thinking,
            )
        )
    return parsed


class GeminiModelRegistry:
    def __init__(self, models: tuple[GeminiModel, ...]) -> None:
        self._static_models: tuple[GeminiModel, ...] = models
        self._static_ids: frozenset[str] = frozenset(model.model_id for model in models)
        self._discovered_models: tuple[GeminiModel, ...] = ()
        self._fetched_at: float | None = None

    @property
    def static_models(self) -> tuple[GeminiModel, ...]:
        return self._static_models

    @property
    def models(self) -> tuple[GeminiModel, ...]:
        if not self._discovered_models:
            return self._static_models
        return self._static_models + self._discovered_models

    def get(self, model_id: str | None) -> GeminiModel | None:
        if not model_id:
            return None
        wanted = model_id.strip().lower().removeprefix("models/")
        return next((model for model in self.models if model.model_id == wanted), None)

    def model_ids(self) -> tuple[str, ...]:
        return tuple(model.model_id for model in self.models)

    def is_fresh(self, *, ttl_seconds: float, now: float | None = None) -> bool:
        if self._fetched_at is None:
            return False
        current = time.monotonic() if now is None else now
        return (current - self._fetched_at) < ttl_seconds

    def update(
        self,
        discovered: Iterable[GeminiModel],
        *,
        fetched_at: float | None = None,
    ) -> tuple[GeminiModel, ...]:
        extras: list[GeminiModel] = []
        seen = set(self._static_ids)
        for model in discovered:
            if model.model_id in seen:
                continue
            seen.add(model.model_id)
            extras.append(model)
        self._discovered_models = tuple(extras)
        self._fetched_at = time.monotonic() if fetched_at is None else fetched_at
        return self.models

    def clear_discovered(self) -> None:
        self._discovered_models = ()
        self._fetched_at = None


GEMINI_FLASH_LITE = GeminiModel(GEMINI_FLASH_LITE_MODEL, GEMINI_FLASH_LITE_MODEL, "minimal")
GEMINI_HYDROGEN_SONAR = GeminiModel(GEMINI_HYDROGEN_SONAR_MODEL, GEMINI_HYDROGEN_SONAR_MODEL, "low")

GEMINI_MODEL_REGISTRY = GeminiModelRegistry(
    models=(
        GeminiModel(GEMINI_NEON_MODEL, GEMINI_NEON_MODEL, None),
        *(GeminiModel(f"{GEMINI_NEON_MODEL}-{level}", GEMINI_NEON_MODEL, level) for level in GEMINI_EFFORT_LEVELS),
        GeminiModel(GEMINI_HYDROGEN_MODEL, GEMINI_HYDROGEN_MODEL, None),
        *(
            GeminiModel(f"{GEMINI_HYDROGEN_MODEL}-{level}", GEMINI_HYDROGEN_MODEL, level)
            for level in GEMINI_EFFORT_LEVELS
        ),
        GEMINI_FLASH_LITE,
        GEMINI_HYDROGEN_SONAR,
    )
)


def get_gemini_model_registry() -> GeminiModelRegistry:
    return GEMINI_MODEL_REGISTRY
