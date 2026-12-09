from __future__ import annotations

import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from pydantic import BaseModel, ConfigDict, StrictBool, StrictStr, TypeAdapter, ValidationError

from app.core.types import JsonValue
from app.core.utils.time import utcnow


class AnthropicModel(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: StrictStr
    type: StrictStr | None = None
    display_name: StrictStr
    created_at: StrictStr | None = None


class AnthropicModelList(BaseModel):
    model_config = ConfigDict(extra="allow")

    data: list[AnthropicModel]
    first_id: StrictStr | None = None
    last_id: StrictStr | None = None
    has_more: StrictBool | None = None


@dataclass(frozen=True, slots=True)
class AnthropicModelRegistrySnapshot:
    models: dict[str, AnthropicModel]
    fetched_at: float
    fetched_at_utc: datetime


class AnthropicModelRegistry:
    def __init__(self, *, ttl_seconds: float = 300.0) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self._ttl_seconds = ttl_seconds
        self._snapshot: AnthropicModelRegistrySnapshot | None = None

    def get_snapshot(self) -> AnthropicModelRegistrySnapshot | None:
        return self._snapshot

    def is_fresh(self, *, ttl_seconds: float | None = None, now: float | None = None) -> bool:
        snapshot = self._snapshot
        if snapshot is None:
            return False
        limit = self._ttl_seconds if ttl_seconds is None else ttl_seconds
        current = time.monotonic() if now is None else now
        return (current - snapshot.fetched_at) < limit

    def get_models_with_fallback(self) -> dict[str, AnthropicModel]:
        if self._snapshot is None:
            return {}
        return self._snapshot.models

    def update(
        self,
        models: Iterable[AnthropicModel] | dict[str, AnthropicModel],
        *,
        fetched_at: float | None = None,
        fetched_at_utc: datetime | None = None,
    ) -> AnthropicModelRegistrySnapshot:
        ordered: dict[str, AnthropicModel] = {}
        if isinstance(models, dict):
            for model_id, model in models.items():
                ordered[model_id] = model
        else:
            for model in models:
                if model.id not in ordered:
                    ordered[model.id] = model
        snapshot = AnthropicModelRegistrySnapshot(
            models=ordered,
            fetched_at=time.monotonic() if fetched_at is None else fetched_at,
            fetched_at_utc=utcnow() if fetched_at_utc is None else fetched_at_utc,
        )
        self._snapshot = snapshot
        return snapshot

    def clear(self) -> None:
        self._snapshot = None


_anthropic_model_registry = AnthropicModelRegistry()


def get_anthropic_model_registry() -> AnthropicModelRegistry:
    return _anthropic_model_registry


_MODEL_LIST_ADAPTER = TypeAdapter(AnthropicModelList)


class ModelListResponse(Protocol):
    def raise_for_status(self) -> None: ...

    async def json(self) -> JsonValue: ...


def parse_model_list_payload(payload: JsonValue) -> AnthropicModelList:
    try:
        return _MODEL_LIST_ADAPTER.validate_python(payload)
    except ValidationError as exc:
        raise ValueError("Invalid Anthropic model list payload") from exc
