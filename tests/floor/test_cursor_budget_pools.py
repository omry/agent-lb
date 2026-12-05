from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.modules.pools.cli_seats import (
    read_seat_accounts,
)


@pytest.mark.asyncio
async def test_pools_api_keeps_accounts_with_corrupt_usage(
    async_client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state = tmp_path / "state.json"
    state.write_text(
        json.dumps(
            {
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "accounts": {
                    "bad": {"vendor": "cursor", "daily": {"2026-09-30": {"grok-4.7-low": {"tokens_in": "abc"}}}},
                    "bad-run": {
                        "vendor": "cursor",
                        "auth_ok": True,
                        "runs": [{"ts": datetime.now(timezone.utc).isoformat(), "tokens_in": "abc"}],
                    },
                    "good": {"vendor": "cursor", "auth_ok": True},
                },
            }
        )
    )
    monkeypatch.setenv("AGENT_LB_SEAT_STATE", str(state))
    response = await async_client.get("/api/pools")
    assert response.status_code == 200
    cursor = next(pool for pool in response.json()["pools"] if pool["id"] == "cursor")
    assert cursor["accounts"] == 3
    assert cursor["eligibleAccounts"] == 3
    seats = read_seat_accounts(state)
    for seat in seats.accounts:
        assert seat.ready
        assert seat.daily == {}
        assert seat.recent_runs == []
        assert seat.last_day.tokens_in == 0
