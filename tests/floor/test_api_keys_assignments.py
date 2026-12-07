from __future__ import annotations

import pytest

from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus
from app.modules.api_keys.service import ApiKeysService
from app.modules.api_keys.service_data import ApiKeyCreateData, ApiKeyUpdateData
from tests.floor.api_keys_service_support import (
    _FakeApiKeysRepository,
    _TransactionalAssignmentFailureRepo,
)

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_update_key_tracks_assignment_scope_after_clear() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    repo._accounts = {
        "acc-a": Account(
            id="acc-a",
            chatgpt_account_id=None,
            email="a@example.com",
            plan_type="plus",
            access_token_encrypted=b"access",
            refresh_token_encrypted=b"refresh",
            id_token_encrypted=b"id",
            last_refresh=utcnow(),
            status=AccountStatus.ACTIVE,
        ),
    }

    created = await service.create_key(
        ApiKeyCreateData(
            name="assignment-scope",
            allowed_models=None,
            expires_at=None,
        )
    )

    scoped = await service.update_key(
        created.id,
        ApiKeyUpdateData(
            assigned_account_ids=["acc-a"],
            assigned_account_ids_set=True,
        ),
    )
    assert scoped.account_assignment_scope_enabled is True
    assert scoped.assigned_account_ids == ["acc-a"]

    cleared = await service.update_key(
        created.id,
        ApiKeyUpdateData(
            assigned_account_ids=[],
            assigned_account_ids_set=True,
        ),
    )
    assert cleared.account_assignment_scope_enabled is False
    assert cleared.assigned_account_ids == []


@pytest.mark.asyncio
async def test_create_key_rolls_back_when_account_assignment_write_fails() -> None:
    repo = _TransactionalAssignmentFailureRepo()
    service = ApiKeysService(repo)
    repo._accounts = {
        "acc-a": Account(
            id="acc-a",
            chatgpt_account_id=None,
            email="a@example.com",
            plan_type="plus",
            access_token_encrypted=b"access",
            refresh_token_encrypted=b"refresh",
            id_token_encrypted=b"id",
            last_refresh=utcnow(),
            status=AccountStatus.ACTIVE,
        ),
    }

    with pytest.raises(RuntimeError, match="assignment insert failed"):
        await service.create_key(
            ApiKeyCreateData(
                name="assignment-scope",
                allowed_models=None,
                expires_at=None,
                assigned_account_ids=["acc-a"],
            )
        )

    assert repo.commit_calls == 0
    assert repo.rollback_calls == 1
    assert repo.rows == {}


@pytest.mark.asyncio
async def test_create_key_rejects_unknown_assigned_accounts() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)

    with pytest.raises(ValueError, match="Unknown account ids: missing-account"):
        await service.create_key(
            ApiKeyCreateData(
                name="assignment-scope",
                allowed_models=None,
                expires_at=None,
                assigned_account_ids=["missing-account"],
            )
        )
