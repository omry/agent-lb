from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from pydantic import BaseModel, ConfigDict, StrictBool, StrictStr, TypeAdapter, ValidationError

from app.core.types import JsonValue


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
class AnthropicModelCatalog:
    models: tuple[AnthropicModel, ...] = ()
    fetched_at: datetime | None = None
    stale: bool = False
    error: str | None = None


@dataclass(frozen=True, slots=True)
class AnthropicModelRegistrySnapshot:
    models: dict[str, AnthropicModel]
    fetched_at: float


class AnthropicModelRegistry:
    def __init__(self) -> None:
        self._snapshot: AnthropicModelRegistrySnapshot | None = None

    def get_snapshot(self) -> AnthropicModelRegistrySnapshot | None:
        return self._snapshot

    def get_models_with_fallback(self) -> dict[str, AnthropicModel]:
        if self._snapshot is None:
            return {}
        return self._snapshot.models


_MODEL_LIST_ADAPTER = TypeAdapter(AnthropicModelList)


class ModelListResponse(Protocol):
    def raise_for_status(self) -> None: ...

    async def json(self) -> JsonValue: ...


def parse_model_list_payload(payload: JsonValue) -> AnthropicModelList:
    try:
        return _MODEL_LIST_ADAPTER.validate_python(payload)
    except ValidationError as exc:
        raise ValueError("Invalid Anthropic model list payload") from exc
