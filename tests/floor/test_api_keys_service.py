from __future__ import annotations

import pytest

from app.modules.api_keys.service import ApiKeysService
from app.modules.api_keys.service_data import ApiKeyCreateData
from tests.floor.api_keys_service_support import (
    _FakeApiKeysRepository,
)

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_create_key_stores_hash_and_prefix() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)

    created = await service.create_key(
        ApiKeyCreateData(
            name="dev-key",
            allowed_models=["o3-pro"],
            expires_at=None,
        )
    )

    assert created.key.startswith("sk-clb-")
    assert created.key_prefix == created.key[:15]
    assert created.allowed_models == ["o3-pro"]
    assert created.traffic_class == "foreground"

    stored = await repo.get_by_id(created.id)
    assert stored is not None
    assert stored.key_hash != created.key
    assert stored.key_prefix == created.key[:15]
    assert stored.traffic_class == "foreground"


@pytest.mark.asyncio
async def test_create_key_rejects_enforced_model_outside_allowed_models() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)

    with pytest.raises(ValueError, match="enforced_model"):
        await service.create_key(
            ApiKeyCreateData(
                name="invalid-policy",
                allowed_models=["model-alpha"],
                enforced_model="model-beta",
                expires_at=None,
            )
        )


@pytest.mark.asyncio
async def test_regenerate_key_rotates_hash_and_prefix() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(ApiKeyCreateData(name="regen-key", allowed_models=None, expires_at=None))

    row_before = await repo.get_by_id(created.id)
    assert row_before is not None
    old_hash = row_before.key_hash
    old_prefix = row_before.key_prefix

    regenerated = await service.regenerate_key(created.id)
    row_after = await repo.get_by_id(created.id)
    assert row_after is not None

    assert regenerated.key.startswith("sk-clb-")
    assert row_after.key_hash != old_hash
    assert row_after.key_prefix != old_prefix
