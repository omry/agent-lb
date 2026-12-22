from __future__ import annotations

import time
from collections.abc import Iterable, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass

GEMINI_NEON_MODEL = "gemini-4-neon"
GEMINI_HELIUM_MODEL = "gemini-helium"
GEMINI_HELIUM_ALIAS = "gemini-4-helium"
GEMINI_HYDROGEN_MODEL = "gemini-4-hydrogen"
GEMINI_PRIMARY_MODELS = (GEMINI_NEON_MODEL, GEMINI_HELIUM_MODEL, GEMINI_HYDROGEN_MODEL)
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


_GEMINI_MODEL_ALIAS_PAIRS = (
    (GEMINI_HELIUM_ALIAS, GEMINI_HELIUM_MODEL),
    (GEMINI_HELIUM_MODEL, GEMINI_HELIUM_ALIAS),
)


def _swap_helium_prefix(model_id: str, source: str, target: str) -> str | None:
    if model_id == source:
        return target
    prefix = f"{source}-"
    if model_id.startswith(prefix):
        suffix = model_id[len(prefix) :]
        if suffix in GEMINI_EFFORT_LEVELS:
            return f"{target}-{suffix}"
    return None


def _normalize_gemini_alias(model_id: str) -> str:
    return _swap_helium_prefix(model_id, GEMINI_HELIUM_ALIAS, GEMINI_HELIUM_MODEL) or model_id


def _alternate_gemini_alias(model_id: str) -> str | None:
    for source, target in _GEMINI_MODEL_ALIAS_PAIRS:
        swapped = _swap_helium_prefix(model_id, source, target)
        if swapped is not None:
            return swapped
    return None


def is_gemini_image_model(model_id: str) -> bool:
    normalized = model_id.strip().lower().removeprefix("models/")
    return "image" in normalized.split("-")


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
        supports_thinking = (
            False
            if is_gemini_image_model(model_id)
            else (supports_thinking_raw if isinstance(supports_thinking_raw, bool) else True)
        )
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
        self._static_canonical_ids: frozenset[str] = frozenset(model.canonical_model for model in models)
        self._discovered_models: tuple[GeminiModel, ...] = ()
        self._fetched_at: float | None = None
        self._account_models: dict[str, frozenset[str]] = {}
        self._ineligible_models: dict[str, set[str]] = {}

    @property
    def static_models(self) -> tuple[GeminiModel, ...]:
        return self._static_models

    @property
    def models(self) -> tuple[GeminiModel, ...]:
        if not self._discovered_models:
            return self._static_models
        return self._static_models + self._discovered_models

    def _canonical(self, model_id: str) -> str:
        wanted = model_id.strip().lower().removeprefix("models/")
        resolved = self.get(wanted)
        if resolved is not None:
            return resolved.canonical_model
        normalized = _normalize_gemini_alias(wanted)
        if normalized.startswith(f"{GEMINI_HELIUM_MODEL}-"):
            return GEMINI_HELIUM_MODEL
        return normalized

    def get(self, model_id: str | None) -> GeminiModel | None:
        if not model_id:
            return None
        wanted = model_id.strip().lower().removeprefix("models/")
        found = next((model for model in self.models if model.model_id == wanted), None)
        if found is not None:
            return found
        alternate = _alternate_gemini_alias(wanted)
        if alternate is None:
            return None
        return next((model for model in self.models if model.model_id == alternate), None)

    def model_ids(self) -> tuple[str, ...]:
        return tuple(model.model_id for model in self.models)

    def has_snapshot(self) -> bool:
        return self._fetched_at is not None

    def is_fresh(self, *, ttl_seconds: float, now: float | None = None) -> bool:
        if self._fetched_at is None:
            return False
        current = time.monotonic() if now is None else now
        return (current - self._fetched_at) < ttl_seconds

    def has_account_eligibility(self, model_id: str | None = None) -> bool:
        if model_id is None:
            return bool(self._account_models or self._ineligible_models)
        canonical = self._canonical(model_id)
        if any(canonical in evicted for evicted in self._ineligible_models.values()):
            return True
        if not self._account_models:
            return False
        return any(canonical in models for models in self._account_models.values())

    def is_account_eligible_for_model(self, account_id: str, model_id: str) -> bool:
        canonical = self._canonical(model_id)
        if canonical in self._ineligible_models.get(account_id, ()):
            return False
        discovered = self._account_models.get(account_id)
        if discovered is None:
            return True
        if canonical in discovered:
            return True
        if any(canonical in models for models in self._account_models.values()):
            return False
        return canonical in self._static_canonical_ids

    def evict_account_model(self, account_id: str, model_id: str) -> None:
        canonical = self._canonical(model_id)
        self._ineligible_models.setdefault(account_id, set()).add(canonical)
        if account_id in self._account_models:
            self._account_models[account_id] = self._account_models[account_id] - {canonical}

    def update(
        self,
        discovered: Iterable[GeminiModel],
        *,
        fetched_at: float | None = None,
        account_models: Mapping[str, Iterable[str]] | None = None,
        active_account_ids: AbstractSet[str] | None = None,
    ) -> tuple[GeminiModel, ...]:
        extras: list[GeminiModel] = []
        seen = set(self._static_ids)
        for model in discovered:
            if model.model_id in seen or _normalize_gemini_alias(model.model_id) in seen:
                continue
            seen.add(model.model_id)
            extras.append(model)
        self._discovered_models = tuple(extras)
        self._fetched_at = time.monotonic() if fetched_at is None else fetched_at
        if account_models is not None:
            merged_account_models: dict[str, frozenset[str]] = {}
            for account_id, existing in self._account_models.items():
                if account_id in account_models:
                    continue
                if active_account_ids is not None and account_id not in active_account_ids:
                    continue
                merged_account_models[account_id] = existing
            for account_id, ids in account_models.items():
                merged_account_models[account_id] = frozenset(self._canonical(item) for item in ids if item.strip())
                self._ineligible_models.pop(account_id, None)
            self._account_models = merged_account_models
        return self.models

    def clear_discovered(self) -> None:
        self._discovered_models = ()
        self._fetched_at = None
        self._account_models.clear()
        self._ineligible_models.clear()


GEMINI_FLASH_LITE = GeminiModel(GEMINI_FLASH_LITE_MODEL, GEMINI_FLASH_LITE_MODEL, "minimal")
GEMINI_HYDROGEN_SONAR = GeminiModel(GEMINI_HYDROGEN_SONAR_MODEL, GEMINI_HYDROGEN_SONAR_MODEL, "low")

GEMINI_MODEL_REGISTRY = GeminiModelRegistry(
    models=(
        GeminiModel(GEMINI_NEON_MODEL, GEMINI_NEON_MODEL, None),
        *(GeminiModel(f"{GEMINI_NEON_MODEL}-{level}", GEMINI_NEON_MODEL, level) for level in GEMINI_EFFORT_LEVELS),
        GeminiModel(GEMINI_HELIUM_MODEL, GEMINI_HELIUM_MODEL, None),
        *(GeminiModel(f"{GEMINI_HELIUM_MODEL}-{level}", GEMINI_HELIUM_MODEL, level) for level in GEMINI_EFFORT_LEVELS),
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
