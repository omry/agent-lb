from __future__ import annotations

import pytest
from sqlalchemy import select

from app.core.utils.time import utcnow
from app.db.request_models import RequestLog
from app.db.session import SessionLocal
from app.modules.accounts.repository import AccountsRepository
from app.modules.request_logs.repository import RequestLogsRepository
from tests.floor.accounts_api_helpers import _make_account as _make_account

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_delete_account_soft_deletes_request_logs(async_client, db_setup):
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        logs_repo = RequestLogsRepository(session)
        await accounts_repo.upsert(_make_account("acc_delete_logs", "delete-logs@example.com"))
        await logs_repo.add_log(
            account_id="acc_delete_logs",
            request_id="req_delete_logs_1",
            model="gpt-5.1",
            input_tokens=10,
            output_tokens=5,
            latency_ms=25,
            status="success",
            error_code=None,
            requested_at=utcnow(),
        )

    delete = await async_client.delete("/api/accounts/acc_delete_logs")
    assert delete.status_code == 200

    async with SessionLocal() as session:
        row = (
            await session.execute(select(RequestLog).where(RequestLog.request_id == "req_delete_logs_1"))
        ).scalar_one()
        assert row.account_id is None
        assert row.deleted_at is not None

    request_logs = await async_client.get("/api/request-logs?limit=10")
    assert request_logs.status_code == 200
    assert request_logs.json()["total"] == 0

    options = await async_client.get("/api/request-logs/options")
    assert options.status_code == 200
    assert options.json()["accountIds"] == []


@pytest.mark.asyncio
async def test_delete_account_with_delete_history_hard_deletes_request_logs(async_client, db_setup):
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        logs_repo = RequestLogsRepository(session)
        await accounts_repo.upsert(_make_account("acc_hard_delete", "hard-delete@example.com"))
        await logs_repo.add_log(
            account_id="acc_hard_delete",
            request_id="req_hard_delete_1",
            model="gpt-5.1",
            input_tokens=10,
            output_tokens=5,
            latency_ms=25,
            status="success",
            error_code=None,
            requested_at=utcnow(),
        )

    delete = await async_client.delete("/api/accounts/acc_hard_delete?delete_history=true")
    assert delete.status_code == 200
    assert delete.json()["status"] == "deleted"

    async with SessionLocal() as session:
        result = await session.execute(select(RequestLog).where(RequestLog.request_id == "req_hard_delete_1"))
        assert result.scalar_one_or_none() is None

    request_logs = await async_client.get("/api/request-logs?limit=10")
    assert request_logs.status_code == 200
    assert request_logs.json()["total"] == 0
