from __future__ import annotations

import json
from dataclasses import replace

import pytest

from app.core.auth.dependencies import validate_proxy_api_key, validate_proxy_api_key_authorization
from app.core.config.settings import get_settings
from app.core.openai.model_registry import get_model_registry
from tests.e2e.test_openai_sdk_compat import (
    _PNG_1X1_B64,
    _PNG_1X1_BYTES,
    DEFAULT_MODEL,
    IMAGE_HOST_MODEL,
    IMAGE_MODEL,
    _make_upstream_model,
    _patch_images_upstream,
)
from tests.e2e.test_openai_sdk_compat import (
    sdk_client as sdk_client,
)

pytestmark = pytest.mark.e2e

CODEX_EDITS = "/backend-api/codex/images/edits"
PNG = f"data:image/png;base64,{_PNG_1X1_B64}"
DISALLOWED_HOST = "gpt-test-disallowed-host"


@pytest.mark.parametrize(
    ("path", "urls"),
    [
        (CODEX_EDITS, [PNG]),
        (CODEX_EDITS, [PNG, "data:image/jpeg;base64,Yg==", "data:image/webp;base64,Yw=="]),
        ("/v1/images/edits", [PNG]),
    ],
)
async def test_json_edit_preserves_references(sdk_client, e2e_client, monkeypatch, path, urls):
    captured = {}
    _patch_images_upstream(monkeypatch, captured=captured)
    prompt = "Change this test swatch to blue."
    response = await e2e_client.post(
        path,
        headers={
            "Authorization": f"Bearer {sdk_client.api_key}",
            "x-codex-turn-metadata": json.dumps({"model": IMAGE_HOST_MODEL}),
            "Content-Type": "application/json; charset=utf-8",
        },
        json={
            "images": [{"image_url": url} for url in urls],
            "prompt": prompt,
            "background": "opaque",
            "model": IMAGE_MODEL,
            "quality": "auto",
            "size": "auto",
        },
    )
    assert response.status_code == 200
    assert response.json()["data"][0]["b64_json"] == "FAKE_IMAGE_B64"
    assert captured["attempts"] == [IMAGE_HOST_MODEL]
    tool = captured["tools"][0]
    assert (tool["model"], tool["action"], tool["background"]) == (IMAGE_MODEL, "edit", "opaque")
    assert captured["input"][0]["content"] == [
        {"type": "input_text", "text": prompt},
        *({"type": "input_image", "image_url": url} for url in urls),
    ]


@pytest.mark.parametrize(
    "body",
    [
        b"{",
        b'{"prompt":"edit","images":[]}',
        b'{"prompt":"edit","images":[{"file_id":"file-1"}]}',
        b'{"prompt":"edit","images":[{"image_url":"https://example.com/image.png"}]}',
        b'{"prompt":"edit","images":[{"image_url":"data:image/png;base64,!"}]}',
        b'{"prompt":"edit","images":[{"image_url":"data:text/plain;base64,YQ=="}]}',
        b'{"images":[{"image_url":"data:image/png;base64,YQ=="}]}',
    ],
)
async def test_invalid_json_edit_never_reaches_upstream(sdk_client, e2e_client, monkeypatch, body):
    captured = {}
    _patch_images_upstream(monkeypatch, captured=captured)
    response = await e2e_client.post(
        CODEX_EDITS,
        headers={"Authorization": f"Bearer {sdk_client.api_key}", "Content-Type": "application/json"},
        content=body,
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request_error"
    assert not captured


async def test_json_mask_matches_multipart_edit(sdk_client, e2e_client, monkeypatch):
    captured = {}
    _patch_images_upstream(monkeypatch, captured=captured)
    headers = {"Authorization": f"Bearer {sdk_client.api_key}"}
    fields = {"prompt": "Add a border", "model": "gpt-image-1"}
    response = await e2e_client.post(
        CODEX_EDITS,
        headers=headers,
        json={**fields, "images": [{"image_url": PNG}], "mask": {"image_url": "data:image/png;base64,YQ=="}},
    )
    assert response.status_code == 200
    content = captured["input"][0]["content"]
    assert len(content) == 3
    assert content[-1]["image_url"] == "data:image/png;base64,YQ=="
    response = await e2e_client.post(
        "/v1/images/edits",
        headers=headers,
        data=fields,
        files={"image[]": ("input.png", _PNG_1X1_BYTES, "image/png"), "mask": ("mask.png", b"a", "image/png")},
    )
    assert response.status_code == 200
    assert captured["input"][0]["content"] == content


async def test_multipart_edit_still_requires_prompt(sdk_client, e2e_client, monkeypatch):
    captured = {}
    _patch_images_upstream(monkeypatch, captured=captured)
    response = await e2e_client.post(
        CODEX_EDITS,
        headers={"Authorization": f"Bearer {sdk_client.api_key}"},
        files={"image": ("input.png", _PNG_1X1_BYTES, "image/png")},
    )
    assert response.status_code == 400
    assert response.json()["error"]["param"] == "prompt"
    assert not captured


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (
            "/backend-api/codex/images/generations",
            {"model": IMAGE_MODEL, "prompt": "Generate this", "stream": True},
        ),
        (CODEX_EDITS, {"model": IMAGE_MODEL, "prompt": "Edit this", "images": [{"image_url": PNG}]}),
    ],
)
async def test_explicit_key_hosts_limit_retry(sdk_client, e2e_client, monkeypatch, path, body):
    snapshot = get_model_registry().get_snapshot()
    assert snapshot is not None
    models = [*snapshot.models.values(), replace(_make_upstream_model(DISALLOWED_HOST), priority=-1)]
    await get_model_registry().update({"plus": models, "pro": models})
    key = await e2e_client.post(
        "/api/api-keys/",
        json={
            "name": "restricted image key",
            "allowedModels": [IMAGE_MODEL, IMAGE_HOST_MODEL, DEFAULT_MODEL],
        },
    )
    assert key.status_code == 200
    captured = {}
    _patch_images_upstream(monkeypatch, captured=captured, rejection="model_not_found")
    response = await e2e_client.post(
        path,
        headers={
            "Authorization": f"Bearer {key.json()['key']}",
            "x-codex-turn-metadata": json.dumps({"model": IMAGE_HOST_MODEL}),
        },
        json=body,
    )
    assert response.status_code == 200
    assert captured["attempts"] == [IMAGE_HOST_MODEL, DEFAULT_MODEL]
    assert DISALLOWED_HOST not in captured["attempts"]
    assert captured["tools"][0]["model"] == IMAGE_MODEL


@pytest.mark.parametrize("path", ["/v1/images/generations", CODEX_EDITS])
@pytest.mark.parametrize(
    "policy",
    [
        {"allowedModels": [IMAGE_MODEL]},
        {"enforcedModel": IMAGE_MODEL},
        {"allowedModels": [IMAGE_MODEL, IMAGE_HOST_MODEL], "enforcedModel": IMAGE_MODEL},
    ],
)
async def test_image_only_key_requires_chat_access(sdk_client, e2e_client, monkeypatch, path, policy):
    key = await e2e_client.post("/api/api-keys/", json={"name": "image only key", **policy})
    assert key.status_code == 200
    captured = {}
    _patch_images_upstream(monkeypatch, captured=captured)
    body: dict[str, object] = {"model": IMAGE_MODEL, "prompt": "A circle"}
    headers = {"Authorization": f"Bearer {key.json()['key']}"}
    if path == CODEX_EDITS:
        body["images"] = [{"image_url": PNG}]
        headers["x-codex-turn-metadata"] = json.dumps({"model": IMAGE_HOST_MODEL})
    response = await e2e_client.post(path, headers=headers, json=body)
    assert not captured
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "model_not_allowed"
    assert "chat model" in response.json()["error"]["message"]


async def _issue_member_key(client, allowed):
    member = await client.post("/api/team/members", json={"name": "Editor", "allowedModels": allowed})
    assert member.status_code == 200
    account = (await client.get("/api/accounts")).json()["accounts"][0]
    issued = await client.post(
        f"/api/team/members/{member.json()['id']}/keys", json={"assignedAccountIds": [account["accountId"]]}
    )
    assert issued.status_code == 200
    return issued.json()


@pytest.mark.parametrize("path", ["/backend-api/codex/images/generations", CODEX_EDITS])
@pytest.mark.parametrize(
    ("key_hosts", "member_hosts", "status", "attempts"),
    [
        ([DEFAULT_MODEL], [IMAGE_HOST_MODEL], 403, []),
        ([IMAGE_HOST_MODEL, DEFAULT_MODEL], [IMAGE_HOST_MODEL], 400, [IMAGE_HOST_MODEL]),
        ([IMAGE_HOST_MODEL], [IMAGE_HOST_MODEL, DEFAULT_MODEL], 400, [IMAGE_HOST_MODEL]),
        ([DEFAULT_MODEL, IMAGE_HOST_MODEL], [DEFAULT_MODEL, IMAGE_HOST_MODEL], 200, [IMAGE_HOST_MODEL, DEFAULT_MODEL]),
    ],
)
async def test_key_and_member_limit_every_image_attempt(
    sdk_client, e2e_client, monkeypatch, path, key_hosts, member_hosts, status, attempts
):
    key = await _issue_member_key(e2e_client, [IMAGE_MODEL, *member_hosts])
    updated = await e2e_client.patch(f"/api/api-keys/{key['id']}", json={"allowedModels": [IMAGE_MODEL, *key_hosts]})
    assert updated.status_code == 200
    captured = {}
    _patch_images_upstream(monkeypatch, captured=captured, rejection="model_not_found")
    body: dict[str, object] = {"model": IMAGE_MODEL, "prompt": "A circle"}
    if path == CODEX_EDITS:
        body["images"] = [{"image_url": PNG}]
    response = await e2e_client.post(
        path,
        headers={
            "Authorization": f"Bearer {key['key']}",
            "x-codex-turn-metadata": json.dumps({"model": IMAGE_HOST_MODEL}),
        },
        json=body,
    )
    assert captured.get("attempts", []) == attempts
    assert response.status_code == status


@pytest.mark.parametrize("path", ["/backend-api/codex/images/generations", CODEX_EDITS])
async def test_member_deleted_after_auth_never_reaches_upstream(sdk_client, e2e_client, monkeypatch, path):
    key = await _issue_member_key(e2e_client, [IMAGE_MODEL, IMAGE_HOST_MODEL])
    authenticated = await validate_proxy_api_key_authorization(f"Bearer {key['key']}")
    assert authenticated is not None and authenticated.member_id
    deleted = await e2e_client.delete(f"/api/team/members/{authenticated.member_id}")
    assert deleted.status_code == 204
    monkeypatch.setitem(e2e_client._transport.app.dependency_overrides, validate_proxy_api_key, lambda: authenticated)
    captured = {}
    _patch_images_upstream(monkeypatch, captured=captured)
    body: dict[str, object] = {"model": IMAGE_MODEL, "prompt": "A circle"}
    if path == CODEX_EDITS:
        body["images"] = [{"image_url": PNG}]
    response = await e2e_client.post(path, json=body)
    assert not captured
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "image_host_unavailable"


@pytest.mark.parametrize(
    ("scope", "extra", "hint", "rejection", "status", "attempts"),
    [
        ("key", ["claude-opus-4-6"], IMAGE_HOST_MODEL, None, 403, []),
        ("key", ["gemini-pro", IMAGE_HOST_MODEL], DEFAULT_MODEL, None, 200, [IMAGE_HOST_MODEL]),
        ("key", ["claude-opus-4-6", "gpt-unavailable"], None, None, 503, []),
        ("member", [], IMAGE_HOST_MODEL, None, 403, []),
        ("member", [IMAGE_HOST_MODEL], DEFAULT_MODEL, None, 200, [IMAGE_HOST_MODEL]),
        ("member", [IMAGE_HOST_MODEL], None, None, 200, [IMAGE_HOST_MODEL]),
        ("member", [IMAGE_HOST_MODEL], IMAGE_HOST_MODEL, "model_not_found", 400, [IMAGE_HOST_MODEL]),
    ],
)
async def test_edit_host_permissions(
    sdk_client, e2e_client, create_api_key, monkeypatch, scope, extra, hint, rejection, status, attempts
):
    allowed = [IMAGE_MODEL, *extra]
    if scope == "member":
        key = await _issue_member_key(e2e_client, allowed)
    else:
        key = await create_api_key(e2e_client, name="editor", allowed_models=allowed)
    captured = {}
    _patch_images_upstream(monkeypatch, captured=captured, rejection=rejection)
    headers = {"Authorization": f"Bearer {key['key']}"}
    if hint:
        headers["x-codex-turn-metadata"] = json.dumps({"model": hint})
    response = await e2e_client.post(
        CODEX_EDITS,
        headers=headers,
        json={"model": IMAGE_MODEL, "prompt": "Edit this", "images": [{"image_url": PNG}]},
    )
    assert captured.get("attempts", []) == attempts
    assert response.status_code == status


@pytest.mark.parametrize("edit", [False, True])
@pytest.mark.parametrize("shared_available", [True, False])
async def test_image_host_excludes_personal_accounts(
    e2e_client, setup_dashboard_password, import_test_account, monkeypatch, edit, shared_available
):
    await setup_dashboard_password(e2e_client)
    for name in ("shared", "personal"):
        await import_test_account(e2e_client, account_id=name, email=f"{name}@example.com")
    accounts = (await e2e_client.get("/api/accounts")).json()["accounts"]
    ids = {item["email"]: item["accountId"] for item in accounts}
    personal = ids["personal@example.com"]
    shared = ids["shared@example.com"]
    await get_model_registry().update_accounts(
        {
            personal: [_make_upstream_model(DEFAULT_MODEL, modalities=("text", "image"))],
            shared: [_make_upstream_model(IMAGE_HOST_MODEL, modalities=("text", "image"))] if shared_available else [],
        },
        account_plan_types={personal: "plus", shared: "plus"},
    )
    monkeypatch.setenv("AGENT_LB_POOL_PERSONAL_ACCOUNT_IDS", personal)
    monkeypatch.setenv("AGENT_LB_PROXY_UNAUTHENTICATED_EXCLUDE_PERSONAL", "true")
    get_settings.cache_clear()
    try:
        captured = {}
        _patch_images_upstream(monkeypatch, captured=captured)
        body = {"model": IMAGE_MODEL, "prompt": "a square"}
        if edit:
            body["images"] = [{"image_url": PNG}]
        response = await e2e_client.post(
            CODEX_EDITS if edit else "/v1/images/generations",
            headers={"x-codex-turn-metadata": json.dumps({"model": DEFAULT_MODEL})},
            json=body,
        )
        if shared_available:
            assert response.status_code == 200, response.text
            assert captured["attempts"] == [IMAGE_HOST_MODEL]
            assert captured["account_id"] == "shared"
        else:
            assert response.status_code == 503, response.text
            assert response.json()["error"]["code"] == "image_host_unavailable"
            assert not captured
    finally:
        get_settings.cache_clear()
