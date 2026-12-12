from __future__ import annotations

import time
from collections.abc import Iterable, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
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
    account_models: dict[str, frozenset[str]] = field(default_factory=dict)


class AnthropicModelRegistry:
    def __init__(self, *, ttl_seconds: float = 300.0) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self._ttl_seconds = ttl_seconds
        self._snapshot: AnthropicModelRegistrySnapshot | None = None
        self._ineligible_models: dict[str, set[str]] = {}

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

    def has_account_eligibility(self, model_id: str | None = None) -> bool:
        snapshot = self._snapshot
        if model_id is None:
            return bool(self._ineligible_models or (snapshot is not None and snapshot.account_models))
        normalized = model_id.strip().lower()
        if any(normalized in evicted for evicted in self._ineligible_models.values()):
            return True
        if snapshot is None or not snapshot.account_models:
            return False
        return model_id in snapshot.models or any(normalized in models for models in snapshot.account_models.values())

    def is_account_eligible_for_model(self, account_id: str, model_id: str) -> bool:
        normalized = model_id.strip().lower()
        if normalized in self._ineligible_models.get(account_id, ()):
            return False
        snapshot = self._snapshot
        if snapshot is None or not snapshot.account_models:
            return True
        discovered = snapshot.account_models.get(account_id)
        if discovered is None:
            return True
        if normalized in discovered:
            return True
        known_anywhere = model_id in snapshot.models or any(
            normalized in models for models in snapshot.account_models.values()
        )
        return not known_anywhere

    def evict_account_model(self, account_id: str, model_id: str) -> None:
        normalized = model_id.strip().lower()
        self._ineligible_models.setdefault(account_id, set()).add(normalized)
        snapshot = self._snapshot
        if snapshot is not None and account_id in snapshot.account_models:
            updated_account_models = dict(snapshot.account_models)
            updated_account_models[account_id] = updated_account_models[account_id] - {normalized}
            self._snapshot = AnthropicModelRegistrySnapshot(
                models=snapshot.models,
                fetched_at=snapshot.fetched_at,
                fetched_at_utc=snapshot.fetched_at_utc,
                account_models=updated_account_models,
            )

    def update(
        self,
        models: Iterable[AnthropicModel] | dict[str, AnthropicModel],
        *,
        fetched_at: float | None = None,
        fetched_at_utc: datetime | None = None,
        account_models: Mapping[str, Iterable[str]] | None = None,
        active_account_ids: AbstractSet[str] | None = None,
    ) -> AnthropicModelRegistrySnapshot:
        ordered: dict[str, AnthropicModel] = {}
        if isinstance(models, dict):
            for model_id, model in models.items():
                ordered[model_id] = model
        else:
            for model in models:
                if model.id not in ordered:
                    ordered[model.id] = model
        previous = self._snapshot
        merged_account_models: dict[str, frozenset[str]] = {}
        if previous is not None and previous.account_models:
            for account_id, existing in previous.account_models.items():
                if account_models is not None and account_id in account_models:
                    continue
                if active_account_ids is not None and account_id not in active_account_ids:
                    continue
                merged_account_models[account_id] = existing
        if account_models is not None:
            for account_id, ids in account_models.items():
                merged_account_models[account_id] = frozenset(item.strip().lower() for item in ids if item.strip())
                self._ineligible_models.pop(account_id, None)
        snapshot = AnthropicModelRegistrySnapshot(
            models=ordered,
            fetched_at=time.monotonic() if fetched_at is None else fetched_at,
            fetched_at_utc=utcnow() if fetched_at_utc is None else fetched_at_utc,
            account_models=merged_account_models,
        )
        self._snapshot = snapshot
        return snapshot

    def clear(self) -> None:
        self._snapshot = None
        self._ineligible_models.clear()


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
