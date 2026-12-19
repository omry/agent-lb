from __future__ import annotations

import json

import pytest

from tests.e2e.test_openai_sdk_compat import (
    _PNG_1X1_B64,
    _PNG_1X1_BYTES,
    IMAGE_HOST_MODEL,
    IMAGE_MODEL,
    _patch_images_upstream,
)
from tests.e2e.test_openai_sdk_compat import (
    sdk_client as sdk_client,
)

pytestmark = pytest.mark.e2e

CODEX_EDITS = "/backend-api/codex/images/edits"
PNG = f"data:image/png;base64,{_PNG_1X1_B64}"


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
