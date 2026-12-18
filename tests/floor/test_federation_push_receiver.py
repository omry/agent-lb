from __future__ import annotations

import logging
from datetime import timedelta
from pathlib import Path

import pytest

from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus
from app.db.request_models import RequestLog
from app.db.session import SessionLocal
from app.modules.accounts.stale_auth_alert import evaluate_stale_auth_alerts
from app.modules.federation.push_receiver import save_binding
from app.modules.pools.pace_curve import account_input as pace_account_input
from app.modules.pools.pace_curve import excluded as pace_excluded
from app.modules.proxy.account_cache import get_account_selection_cache
from tests.floor.federation_push_helpers import _HOUR_MS as _HOUR_MS
from tests.floor.federation_push_helpers import _LOCAL_INSTANCE_ID as _LOCAL_INSTANCE_ID
from tests.floor.federation_push_helpers import _MIRROR_TOKEN as _MIRROR_TOKEN
from tests.floor.federation_push_helpers import _PULL_PEER_INSTANCE_ID as _PULL_PEER_INSTANCE_ID
from tests.floor.federation_push_helpers import _SENDER_INSTANCE_ID as _SENDER_INSTANCE_ID
from tests.floor.federation_push_helpers import _STRANGER_IP as _STRANGER_IP
from tests.floor.federation_push_helpers import _account as _account
from tests.floor.federation_push_helpers import _decrypt as _decrypt
from tests.floor.federation_push_helpers import _get_account as _get_account
from tests.floor.federation_push_helpers import _nate_source as _nate_source
from tests.floor.federation_push_helpers import _push as _push
from tests.floor.federation_push_helpers import _push_body as _push_body
from tests.floor.federation_push_helpers import _seed_account as _seed_account
from tests.floor.federation_push_helpers import _snapshot_accounts as _snapshot_accounts
from tests.floor.federation_push_helpers import _write_sources as _write_sources
from tests.floor.federation_push_helpers import sources_path as sources_path
from tests.floor.federation_push_helpers import whois_calls as whois_calls

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_new_accounts_become_mirrored_rows_owned_by_sender(
    async_client, app_instance, sources_path: Path, whois_calls
) -> None:
    _write_sources(sources_path, [_nate_source()])

    response = await _push(app_instance, _push_body(_account("x"), _account("y")))

    assert response.status_code == 200, response.text
    body = response.json()
    assert sorted(body["accepted"]) == ["x", "y"]
    assert body["skipped"] == []
    assert body["removed"] == []
    for account_id in ("x", "y"):
        row = await _get_account(account_id)
        assert row is not None
        assert row.owner_instance == _SENDER_INSTANCE_ID
        assert row.status == AccountStatus.ACTIVE
        assert _decrypt(row.access_token_encrypted) == f"pushed-access-{account_id}"
        assert _decrypt(row.refresh_token_encrypted) == ""

    blank_alias_push = await _push(
        app_instance,
        _push_body(
            {**_account("x"), "alias": None},
            {**_account("y"), "alias": "   "},
        ),
    )
    assert blank_alias_push.status_code == 200, blank_alias_push.text
    for account_id in ("x", "y"):
        row = await _get_account(account_id)
        assert row is not None
        assert row.alias == f"{account_id}-alias"


@pytest.mark.asyncio
async def test_locally_owned_and_foreign_owned_ids_are_not_overwritten(
    async_client, app_instance, sources_path: Path, whois_calls
) -> None:
    await _seed_account("a", owner_instance=_LOCAL_INSTANCE_ID, access_token="local-a")
    await _seed_account("n", owner_instance=None, access_token="local-n")
    await _seed_account("b", owner_instance=_PULL_PEER_INSTANCE_ID, access_token="laptop-b")
    _write_sources(sources_path, [_nate_source()])
    before = await _snapshot_accounts()

    response = await _push(app_instance, _push_body(_account("a"), _account("n"), _account("b")))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["accepted"] == []
    assert {(skip["account_id"], skip["reason"]) for skip in body["skipped"]} == {
        ("a", "conflict_owned_elsewhere"),
        ("n", "conflict_owned_elsewhere"),
        ("b", "conflict_owned_elsewhere"),
    }
    assert await _snapshot_accounts() == before


@pytest.mark.asyncio
async def test_unrouted_expired_and_overflow_accounts_are_skipped(
    async_client, app_instance, sources_path: Path, whois_calls
) -> None:
    _write_sources(sources_path, [_nate_source(max_accounts=2)])

    response = await _push(
        app_instance,
        _push_body(
            _account("p", provider="made-up"),
            _account("e", expires_in_ms=-_HOUR_MS),
            _account("l1"),
            _account("l2"),
            _account("l3"),
        ),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["accepted"] == ["l1", "l2"]
    assert [(skip["account_id"], skip["reason"]) for skip in body["skipped"]] == [
        ("p", "unsupported_provider"),
        ("e", "expired_token"),
        ("l3", "over_limit"),
    ]
    for skipped_id in ("p", "e", "l3"):
        assert await _get_account(skipped_id) is None


@pytest.mark.asyncio
async def test_dropped_accounts_are_deactivated_scoped_to_that_owner_and_come_back_on_repush(
    async_client, app_instance, sources_path: Path, whois_calls
) -> None:
    await _seed_account("z", owner_instance=_PULL_PEER_INSTANCE_ID, access_token="laptop-z")
    await _seed_account("o", owner_instance=_LOCAL_INSTANCE_ID, access_token="local-o")
    await _seed_account("n", owner_instance=None, access_token="local-n")
    _write_sources(sources_path, [_nate_source()])
    first = await _push(app_instance, _push_body(_account("x"), _account("y")))
    assert first.status_code == 200, first.text
    others = {"z", "o", "n"}
    others_before = {k: v for k, v in (await _snapshot_accounts()).items() if k in others}

    second = await _push(app_instance, _push_body(_account("x", token="pushed-access-x-2")))
    assert second.status_code == 200, second.text
    assert second.json()["accepted"] == ["x"]
    assert second.json()["removed"] == ["y"]
    x_row = await _get_account("x")
    y_row = await _get_account("y")
    assert x_row is not None and x_row.status == AccountStatus.ACTIVE
    assert _decrypt(x_row.access_token_encrypted) == "pushed-access-x-2"
    assert y_row is not None
    assert y_row.status == AccountStatus.DEACTIVATED
    assert y_row.owner_instance == _SENDER_INSTANCE_ID
    assert _decrypt(y_row.access_token_encrypted) != "pushed-access-y"

    third = await _push(app_instance, _push_body(_account("x"), _account("y", token="pushed-access-y-2")))
    assert third.status_code == 200, third.text
    assert sorted(third.json()["accepted"]) == ["x", "y"]
    y_row = await _get_account("y")
    assert y_row is not None and y_row.status == AccountStatus.ACTIVE
    assert _decrypt(y_row.access_token_encrypted) == "pushed-access-y-2"

    empty = await _push(app_instance, _push_body())
    assert empty.status_code == 200, empty.text
    assert sorted(empty.json()["removed"]) == ["x", "y"]
    for account_id in ("x", "y"):
        row = await _get_account(account_id)
        assert row is not None and row.status == AccountStatus.DEACTIVATED
        assert _decrypt(row.access_token_encrypted) != "pushed-access-x"

    assert {k: v for k, v in (await _snapshot_accounts()).items() if k in others} == others_before


@pytest.mark.asyncio
async def test_changes_invalidate_the_selection_cache(
    async_client, app_instance, sources_path: Path, whois_calls
) -> None:
    _write_sources(sources_path, [_nate_source()])
    cache = get_account_selection_cache()

    generation = cache.generation
    upserted = await _push(app_instance, _push_body(_account("x")))
    assert upserted.status_code == 200, upserted.text
    assert cache.generation > generation

    generation = cache.generation
    removed = await _push(app_instance, _push_body())
    assert removed.status_code == 200, removed.text
    assert removed.json()["removed"] == ["x"]
    assert cache.generation > generation


@pytest.mark.asyncio
async def test_usage_is_filtered_to_accepted_accounts(
    async_client, app_instance, sources_path: Path, whois_calls
) -> None:
    await _seed_account("o", owner_instance=_LOCAL_INSTANCE_ID)
    _write_sources(sources_path, [_nate_source()])

    first = await _push(app_instance, _push_body(_account("x")))
    assert first.status_code == 200, first.text
    now = utcnow()
    async with SessionLocal() as session:
        for index, account_id in enumerate(("x", "o", "x")):
            session.add(
                RequestLog(
                    account_id=account_id,
                    provider="anthropic",
                    session_id=f"session-{index}",
                    request_id=f"request-{index}",
                    requested_at=now,
                    model="claude-test",
                    input_tokens=10,
                    output_tokens=2,
                    cost_usd=0.1,
                    status="success",
                )
            )
        await session.commit()

    response = await _push(app_instance, _push_body(_account("x")))

    assert response.status_code == 200, response.text
    usage = response.json()["usage"]
    assert {row["account_id"] for row in usage} == {"x"}
    assert sum(row["requests"] for row in usage) == 2


@pytest.mark.asyncio
async def test_tokens_never_leave_the_receiver(
    async_client, app_instance, sources_path: Path, whois_calls, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    await _seed_account("a", owner_instance=_LOCAL_INSTANCE_ID, access_token="local-a", refresh_token="local-refresh-a")
    _write_sources(sources_path, [_nate_source(max_accounts=1)])
    pushed_tokens = ["secret-live-token", "secret-expired-token", "secret-over-token", "secret-conflict-token"]
    secrets = [*pushed_tokens, "local-a", "local-refresh-a"]

    accepted = await _push(
        app_instance,
        _push_body(
            _account("x", token=pushed_tokens[0]),
            _account("e", token=pushed_tokens[1], expires_in_ms=-_HOUR_MS),
            _account("l", token=pushed_tokens[2]),
            _account("a", token=pushed_tokens[3]),
        ),
    )
    refused = await _push(app_instance, _push_body(_account("x", token=pushed_tokens[0])), ip=_STRANGER_IP)
    conflict = await _push(app_instance, _push_body(_account("x", token=pushed_tokens[0]), instance_id="other-lb"))

    assert (accepted.status_code, refused.status_code, conflict.status_code) == (200, 403, 409)
    assert {skip["reason"] for skip in accepted.json()["skipped"]} == {
        "expired_token",
        "over_limit",
        "conflict_owned_elsewhere",
    }
    for response in (accepted, refused, conflict):
        for secret in secrets:
            assert secret not in response.text
    for secret in secrets:
        assert secret not in caplog.text


@pytest.mark.asyncio
async def test_mirror_export_withholds_pushed_credentials_but_reports_presence(
    async_client, app_instance, sources_path: Path, whois_calls
) -> None:
    await _seed_account("o", owner_instance=_LOCAL_INSTANCE_ID, access_token="local-o")
    mirror_headers = {"Authorization": f"Bearer {_MIRROR_TOKEN}"}
    before = await async_client.get("/api/federation/mirror", headers=mirror_headers)
    assert before.status_code == 200, before.text
    _write_sources(sources_path, [_nate_source()])

    pushed = await _push(app_instance, _push_body(_account("x")))
    assert pushed.status_code == 200, pushed.text
    after = await async_client.get("/api/federation/mirror", headers=mirror_headers)

    assert after.status_code == 200, after.text
    assert after.json()["accounts"] == before.json()["accounts"]
    assert set(after.json()["present_account_ids"]) == {"o", "x"}
    assert "pushed-access-x" not in after.text


@pytest.mark.asyncio
async def test_health_distinguishes_push_rejected_from_absent_and_excludes_stale_active(
    async_client, app_instance, sources_path: Path, whois_calls
) -> None:
    _write_sources(sources_path, [_nate_source()])
    save_binding(sources_path.with_name("federation-push-state.json"), {"nate": _SENDER_INSTANCE_ID})
    expired_at = utcnow() - timedelta(hours=30)
    for account_id in ("nate-codex-1", "nate-codex-2"):
        await _seed_account(account_id, owner_instance=_SENDER_INSTANCE_ID, refresh_token="")
    async with SessionLocal() as session:
        for account_id in ("nate-codex-1", "nate-codex-2"):
            row = await session.get(Account, account_id)
            assert row is not None
            row.provider = "openai"
            row.plan_type = "pro"
            row.status = AccountStatus.ACTIVE
            row.access_expires_at = expired_at
        await session.commit()
        seeded_rows = [
            await session.get(Account, "nate-codex-1"),
            await session.get(Account, "nate-codex-2"),
        ]
    accounts_list = [row for row in seeded_rows if row is not None]

    status_absent = await async_client.get("/api/federation/status")
    assert status_absent.status_code == 200, status_absent.text
    push_status_absent = status_absent.json()["pushReceiver"]
    assert push_status_absent["syncState"] == "absent"
    assert push_status_absent["rejectionCount"] == 0

    accounts_absent = await async_client.get("/api/accounts")
    assert accounts_absent.status_code == 200, accounts_absent.text
    for row in accounts_absent.json()["accounts"]:
        assert row["status"] == "active"
        assert row["ownerStale"] is True
        assert [problem["code"] for problem in row["problems"]] == ["owner_stale"]
        assert "no push updates" in row["problems"][0]["message"]

    availability_absent = await async_client.get("/api/availability")
    assert availability_absent.status_code == 200, availability_absent.text
    openai_avail_absent = availability_absent.json()["providers"]["openai"]
    assert openai_avail_absent["available"] == 0
    assert {item["status"] for item in openai_avail_absent["unavailable"]} == {"owner_stale"}

    headroom_absent = await async_client.get("/api/pools/headroom?include=accounts")
    assert headroom_absent.status_code == 200, headroom_absent.text
    openai_pool_absent = headroom_absent.json()["pools"]["openai"]
    assert openai_pool_absent["usable"] == 0
    assert openai_pool_absent["owner_stale"] == 2
    assert openai_pool_absent["owner_push_rejected"] == 0
    assert openai_pool_absent["auth_healthy"] is False
    assert openai_pool_absent["unhealthy_reason"] == "owner_stale"
    assert all(not item["usable"] for item in headroom_absent.json()["accounts"] if item["provider"] == "openai")

    absent_alerts, _, _ = evaluate_stale_auth_alerts(
        accounts_list,
        now=utcnow(),
        local_instance_id=_LOCAL_INSTANCE_ID,
        state={"first_seen": {}, "last_alerted": {}},
        sources_path=sources_path,
    )
    assert any("owner_stale (no push updates)" in line for line in absent_alerts)
    assert any("0/2 usable (2 owner_stale)" in line for line in absent_alerts)

    refused = await _push(
        app_instance,
        _push_body(
            _account("nate-codex-1", provider="openai"),
            _account("nate-codex-2", provider="openai"),
        ),
        ip=_STRANGER_IP,
    )
    assert refused.status_code == 403

    status_rejected = await async_client.get("/api/federation/status")
    assert status_rejected.status_code == 200, status_rejected.text
    push_status_rejected = status_rejected.json()["pushReceiver"]
    assert push_status_rejected["syncState"] == "rejected"
    assert push_status_rejected["lastRejectedStatus"] == 403
    assert push_status_rejected["lastRejectedReason"] == "source_not_allowed"
    assert push_status_rejected["rejectionCount"] == 1

    accounts_rejected = await async_client.get("/api/accounts")
    assert accounts_rejected.status_code == 200, accounts_rejected.text
    for row in accounts_rejected.json()["accounts"]:
        assert row["status"] == "active"
        assert row["ownerStale"] is True
        assert [problem["code"] for problem in row["problems"]] == ["owner_push_rejected"]
        assert "HTTP 403" in row["problems"][0]["message"]

    availability_rejected = await async_client.get("/api/availability")
    assert availability_rejected.status_code == 200, availability_rejected.text
    openai_avail_rejected = availability_rejected.json()["providers"]["openai"]
    assert openai_avail_rejected["available"] == 0
    assert {item["status"] for item in openai_avail_rejected["unavailable"]} == {"owner_push_rejected"}

    headroom_rejected = await async_client.get("/api/pools/headroom?include=accounts")
    assert headroom_rejected.status_code == 200, headroom_rejected.text
    openai_pool_rejected = headroom_rejected.json()["pools"]["openai"]
    assert openai_pool_rejected["usable"] == 0
    assert openai_pool_rejected["owner_push_rejected"] == 2
    assert openai_pool_rejected["owner_stale"] == 0
    assert openai_pool_rejected["auth_healthy"] is False
    assert openai_pool_rejected["unhealthy_reason"] == "owner_push_rejected"
    assert all(not item["usable"] for item in headroom_rejected.json()["accounts"] if item["provider"] == "openai")

    rejected_alerts, _, _ = evaluate_stale_auth_alerts(
        accounts_list,
        now=utcnow(),
        local_instance_id=_LOCAL_INSTANCE_ID,
        state={"first_seen": {}, "last_alerted": {}},
        sources_path=sources_path,
    )
    assert any("owner_push_rejected" in line and "HTTP 403 source_not_allowed" in line for line in rejected_alerts)
    assert any("0/2 usable (2 owner_push_rejected)" in line for line in rejected_alerts)

    from app.modules.accounts.schemas import AccountProblem, AccountSummary, AccountUsage

    stale_summary = AccountSummary(
        account_id="nate-codex-1",
        email="nate-codex-1@example.com",
        display_name="nate-codex-1",
        plan_type="pro",
        status="active",
        provider="openai",
        owner_stale=True,
        problems=[AccountProblem(code="owner_push_rejected", message="rejected")],
        usage=AccountUsage(secondary_remaining_percent=80.0),
        reset_at_secondary=utcnow() + timedelta(days=3),
    )
    assert pace_excluded(stale_summary) is True
    pace_row = pace_account_input(stale_summary)
    assert pace_row is not None and pace_row.eligible is False

    accepted = await _push(
        app_instance,
        _push_body(
            _account("nate-codex-1", provider="openai"),
            _account("nate-codex-2", provider="openai"),
        ),
    )
    assert accepted.status_code == 200, accepted.text

    status_ok = await async_client.get("/api/federation/status")
    assert status_ok.status_code == 200, status_ok.text
    assert status_ok.json()["pushReceiver"]["syncState"] == "ok"

    headroom_ok = await async_client.get("/api/pools/headroom")
    assert headroom_ok.status_code == 200, headroom_ok.text
    openai_pool_ok = headroom_ok.json()["pools"]["openai"]
    assert openai_pool_ok["usable"] == 2
    assert openai_pool_ok["auth_healthy"] is True
    assert openai_pool_ok["unhealthy_reason"] is None
