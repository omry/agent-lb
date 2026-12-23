from __future__ import annotations

import base64
import json
from dataclasses import replace
from typing import Any

import openai
import pytest
import pytest_asyncio
from httpx import AsyncClient
from pydantic import BaseModel

import app.modules.proxy.service as proxy_module
from app.core.clients.proxy import ProxyResponseError
from app.core.config.settings import get_settings
from app.core.errors import openai_error
from app.core.openai.model_registry import (
    ReasoningLevel,
    UpstreamModel,
    get_model_registry,
)
from tests.e2e.sdk_response_events import (
    codex_rate_limits_event,
    function_call_output_block,
    message_output_block,
    response_completed_empty,
    response_created,
    sse,
)

pytestmark = pytest.mark.e2e

DEFAULT_MODEL = "gpt-5.5"
IMAGE_HOST_MODEL = "gpt-discovered"
IMAGE_MODEL = "gpt-image-2"


def _make_upstream_model(slug: str, *, modalities: tuple[str, ...] = ("text",)) -> UpstreamModel:
    return UpstreamModel(
        slug=slug,
        display_name=slug,
        description=f"Test model {slug}",
        context_window=272000,
        input_modalities=modalities,
        supported_reasoning_levels=(ReasoningLevel(effort="medium", description="default"),),
        default_reasoning_level="medium",
        supports_reasoning_summaries=False,
        support_verbosity=False,
        default_verbosity=None,
        prefer_websockets=False,
        supports_parallel_tool_calls=True,
        supported_in_api=True,
        minimal_client_version=None,
        priority=0,
        available_in_plans=frozenset({"plus", "pro"}),
        raw={},
    )


@pytest_asyncio.fixture
async def sdk_client(
    e2e_client: AsyncClient,
    setup_dashboard_password,
    enable_api_key_auth,
    create_api_key,
    import_test_account,
):

    await setup_dashboard_password(e2e_client)
    await enable_api_key_auth(e2e_client)
    created = await create_api_key(e2e_client, name="e2e-sdk-compat")
    await import_test_account(
        e2e_client,
        account_id="acc_e2e_compat",
        email="e2e-compat@example.com",
    )

    registry = get_model_registry()
    models = [
        _make_upstream_model(DEFAULT_MODEL, modalities=("text", "image")),
        replace(_make_upstream_model(IMAGE_HOST_MODEL, modalities=("text", "image")), priority=2),
        _make_upstream_model(IMAGE_MODEL, modalities=("text", "image")),
        _make_upstream_model("gpt-image-1", modalities=("text", "image")),
    ]
    await registry.update({"plus": models, "pro": models})

    transport = e2e_client._transport  # noqa: SLF001
    import httpx

    client = openai.AsyncOpenAI(
        api_key=created["key"],
        base_url="http://testserver/v1",
        http_client=httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ),
    )
    yield client
    await client.close()


def _patch_upstream_stream(monkeypatch, blocks: list[str]) -> None:
    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False):
        for block in blocks:
            yield block

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)


class TestChatCompletions:
    @pytest.mark.asyncio
    async def test_non_streaming_plain_text(self, sdk_client, monkeypatch):
        resp_id = "resp_chat_nonstream"
        _patch_upstream_stream(
            monkeypatch,
            [
                codex_rate_limits_event(),
                response_created(resp_id, 0),
                *message_output_block("msg_a", "hi there", 0, 1),
                response_completed_empty(resp_id, 7),
            ],
        )

        result = await sdk_client.chat.completions.create(
            model=DEFAULT_MODEL,
            messages=[{"role": "user", "content": "hello"}],
        )

        assert result.choices
        assert result.choices[0].message.role == "assistant"
        assert result.choices[0].message.content == "hi there"
        assert result.choices[0].finish_reason in {"stop", "length"}

    @pytest.mark.asyncio
    async def test_streaming_plain_text(self, sdk_client, monkeypatch):
        resp_id = "resp_chat_stream"
        _patch_upstream_stream(
            monkeypatch,
            [
                codex_rate_limits_event(),
                response_created(resp_id, 0),
                *message_output_block("msg_b", "streamed content", 0, 1),
                response_completed_empty(resp_id, 7),
            ],
        )

        chunks: list[str] = []
        roles_seen: list[str | None] = []
        async with await sdk_client.chat.completions.create(
            model=DEFAULT_MODEL,
            messages=[{"role": "user", "content": "stream"}],
            stream=True,
        ) as stream:
            async for chunk in stream:
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                if delta.role:
                    roles_seen.append(delta.role)
                if delta.content:
                    chunks.append(delta.content)

        joined = "".join(chunks)
        assert "streamed content" in joined
        assert "assistant" in roles_seen

    @pytest.mark.asyncio
    async def test_tool_call_non_streaming(self, sdk_client, monkeypatch):
        resp_id = "resp_chat_tool"
        _patch_upstream_stream(
            monkeypatch,
            [
                codex_rate_limits_event(),
                response_created(resp_id, 0),
                *function_call_output_block(
                    "call_w",
                    "get_weather",
                    '{"city":"Seoul"}',
                    0,
                    1,
                ),
                response_completed_empty(resp_id, 5),
            ],
        )

        result = await sdk_client.chat.completions.create(
            model=DEFAULT_MODEL,
            messages=[{"role": "user", "content": "weather?"}],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "get_weather",
                        "description": "get weather",
                        "parameters": {
                            "type": "object",
                            "properties": {"city": {"type": "string"}},
                            "required": ["city"],
                        },
                    },
                }
            ],
        )

        message = result.choices[0].message
        assert message.tool_calls
        tc = message.tool_calls[0]
        assert tc.function.name == "get_weather"
        assert json.loads(tc.function.arguments) == {"city": "Seoul"}
        assert result.choices[0].finish_reason == "tool_calls"


class _CityForecast(BaseModel):
    city: str
    temperature_c: int


class TestResponsesParse:
    @pytest.mark.asyncio
    async def test_parse_with_pydantic_text_format(self, sdk_client, monkeypatch):

        resp_id = "resp_parse_struct"
        payload = json.dumps({"city": "Seoul", "temperature_c": 21})
        _patch_upstream_stream(
            monkeypatch,
            [
                codex_rate_limits_event(),
                response_created(resp_id, 0),
                *message_output_block("msg_parse", payload, 0, 1),
                response_completed_empty(resp_id, 7),
            ],
        )

        result = await sdk_client.responses.parse(
            model=DEFAULT_MODEL,
            input=[{"role": "user", "content": "forecast for Seoul"}],
            text_format=_CityForecast,
        )

        assert result.output_parsed == _CityForecast(
            city="Seoul",
            temperature_c=21,
        )


_PNG_1X1_B64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNgAAIAAAUAAen63NgAAAAASUVORK5CYII="
_PNG_1X1_BYTES = base64.b64decode(_PNG_1X1_B64)


def _patch_images_upstream(
    monkeypatch,
    *,
    result_b64: str = "FAKE_IMAGE_B64",
    revised_prompt: str = "neat",
    resp_id: str = "resp_img",
    size: str = "1024x1024",
    output_format: str = "png",
    input_tokens: int = 11,
    output_tokens: int = 17,
    captured: dict[str, Any] | None = None,
    rejection: str | dict[str, str] | None = None,
) -> None:

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del headers, access_token, base_url, raise_for_status, kwargs
        if captured is not None:
            captured.setdefault("attempts", []).append(payload.model)
            captured["model"] = payload.model
            captured["account_id"] = account_id
            captured["tools"] = list(payload.tools)
            captured["input"] = payload.input
        if rejection and payload.model == IMAGE_HOST_MODEL:
            if isinstance(rejection, dict):
                yield sse({"type": "error", "sequence_number": 0, "message": "image request rejected", **rejection})
                return
            if rejection in ("late", "early"):
                if rejection == "late":
                    yield response_created(resp_id, 0)
                yield sse({"type": "response.failed", "response": openai_error("model_not_found", "host unavailable")})
                return
            raise ProxyResponseError(400, openai_error(rejection, "image request rejected"))
        yield sse(
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "type": "image_generation_call",
                    "id": "ig_e2e",
                    "status": "completed",
                    "result": result_b64,
                    "revised_prompt": revised_prompt,
                    "size": size,
                    "quality": "low",
                    "background": "auto",
                    "output_format": output_format,
                },
            }
        )
        yield sse(
            {
                "type": "response.completed",
                "response": {
                    "id": resp_id,
                    "object": "response",
                    "status": "completed",
                    "tool_usage": {
                        "image_gen": {
                            "input_tokens": input_tokens,
                            "output_tokens": output_tokens,
                        },
                    },
                },
            }
        )

    async def fake_ensure_fresh(self, account, **kwargs):
        del self, kwargs
        return account

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_ensure_fresh_with_budget",
        fake_ensure_fresh,
    )


class TestImages:
    @pytest.mark.asyncio
    async def test_generate_returns_b64_image(self, sdk_client, monkeypatch):

        captured: dict[str, Any] = {}
        _patch_images_upstream(
            monkeypatch,
            result_b64="GENERATED_B64",
            revised_prompt="a clean red circle",
            captured=captured,
        )

        result = await sdk_client.images.generate(
            model=IMAGE_MODEL,
            prompt="a red circle",
            extra_headers={"x-codex-turn-metadata": json.dumps({"model": IMAGE_HOST_MODEL})},
            n=1,
            size="1024x1024",
            quality="low",
        )

        assert result.data
        assert result.data[0].b64_json == "GENERATED_B64"

        assert result.data[0].revised_prompt == "a clean red circle"

        assert captured["model"] == IMAGE_HOST_MODEL
        tools = captured["tools"]
        assert tools, "image_generation tool must be forwarded to upstream"
        assert tools[0]["type"] == "image_generation"
        assert tools[0]["model"] == IMAGE_MODEL

    @pytest.mark.asyncio
    async def test_edit_returns_b64_image(self, sdk_client, monkeypatch):

        captured: dict[str, Any] = {}
        _patch_images_upstream(
            monkeypatch,
            result_b64="EDITED_B64",
            revised_prompt="edited",
            captured=captured,
        )

        result = await sdk_client.images.edit(
            model="gpt-image-1",
            image=("input.png", _PNG_1X1_BYTES, "image/png"),
            prompt="add a yellow border",
            extra_headers={"x-codex-turn-metadata": json.dumps({"model": IMAGE_HOST_MODEL})},
            n=1,
            size="1024x1024",
        )

        assert result.data
        assert result.data[0].b64_json == "EDITED_B64"
        assert captured["model"] == IMAGE_HOST_MODEL
        assert captured["tools"][0]["model"] == "gpt-image-1"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "metadata", [None, "invalid", "[]", '{"model":[]}', '{"model":"unknown"}', '{"model":"gpt-image-2"}']
    )
    async def test_generation_discovers_host(self, sdk_client, monkeypatch, metadata):
        captured = {}
        _patch_images_upstream(monkeypatch, captured=captured)
        headers = {"x-codex-turn-metadata": metadata} if metadata is not None else {}
        await sdk_client.images.generate(model=IMAGE_MODEL, prompt="a circle", extra_headers=headers)
        assert captured["attempts"] == [DEFAULT_MODEL]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "rejection",
        ["model_not_found", "early", "unsupported_tool", {"code": "model_not_found", "param": "model"}],
    )
    async def test_codex_alias_falls_back_once(self, sdk_client, e2e_client, monkeypatch, rejection):
        captured = {}
        _patch_images_upstream(monkeypatch, captured=captured, rejection=rejection)
        response = await e2e_client.post(
            "/backend-api/codex/images/generations",
            headers={
                "Authorization": f"Bearer {sdk_client.api_key}",
                "x-codex-turn-metadata": json.dumps({"model": IMAGE_HOST_MODEL}),
            },
            json={"model": IMAGE_MODEL, "prompt": "a circle", "stream": True},
        )
        assert response.status_code == 200
        assert "image_generation.completed" in response.text
        assert captured["attempts"] == [IMAGE_HOST_MODEL, DEFAULT_MODEL]
        assert captured["tools"][0]["model"] == IMAGE_MODEL

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "rejection",
        [
            "invalid_request_error",
            "late",
            {"code": "invalid_request_error", "param": "prompt"},
            {"code": "model_not_found", "param": "tools[0].model"},
        ],
    )
    async def test_no_replay_on_other_errors_or_after_stream_start(self, sdk_client, monkeypatch, rejection):
        captured = {}
        _patch_images_upstream(monkeypatch, captured=captured, rejection=rejection)
        with pytest.raises(openai.APIStatusError):
            await sdk_client.with_options(max_retries=0).images.generate(
                model=IMAGE_MODEL,
                prompt="a circle",
                extra_headers={"x-codex-turn-metadata": json.dumps({"model": IMAGE_HOST_MODEL})},
            )
        assert captured["attempts"] == [IMAGE_HOST_MODEL]

    @pytest.mark.asyncio
    async def test_legacy_host_setting_cannot_override_client_or_discovery(self, sdk_client, monkeypatch):
        monkeypatch.setenv("AGENT_LB_IMAGES_HOST_MODEL", "gpt-retired")
        get_settings.cache_clear()
        captured = {}
        _patch_images_upstream(monkeypatch, captured=captured)
        await sdk_client.images.generate(
            model=IMAGE_MODEL,
            prompt="a circle",
            extra_headers={"x-codex-turn-metadata": json.dumps({"model": IMAGE_HOST_MODEL})},
        )
        await sdk_client.images.generate(model=IMAGE_MODEL, prompt="a square")
        assert captured["attempts"] == [IMAGE_HOST_MODEL, DEFAULT_MODEL]

    @pytest.mark.asyncio
    async def test_codex_host_respects_account_scope(self, sdk_client, e2e_client, monkeypatch):
        accounts = (await e2e_client.get("/api/accounts")).json()["accounts"]
        account_id = accounts[0]["accountId"]
        key = await e2e_client.post("/api/api-keys/", json={"name": "scoped", "assignedAccountIds": [account_id]})
        assert key.status_code == 200
        await get_model_registry().update_accounts(
            {account_id: [_make_upstream_model(DEFAULT_MODEL)], "other": [_make_upstream_model(IMAGE_HOST_MODEL)]},
            account_plan_types={account_id: "plus", "other": "plus"},
        )
        captured = {}
        _patch_images_upstream(monkeypatch, captured=captured)
        await sdk_client.with_options(api_key=key.json()["key"]).images.generate(
            model=IMAGE_MODEL,
            prompt="a circle",
            extra_headers={"x-codex-turn-metadata": json.dumps({"model": IMAGE_HOST_MODEL})},
        )
        assert captured["attempts"] == [DEFAULT_MODEL]

    @pytest.mark.asyncio
    async def test_edit_requires_eligible_host(self, sdk_client, monkeypatch):
        hidden = replace(
            _make_upstream_model(IMAGE_HOST_MODEL, modalities=("text", "image")), raw={"visibility": "hide"}
        )
        models = [
            hidden,
            _make_upstream_model(DEFAULT_MODEL),
            _make_upstream_model(IMAGE_MODEL, modalities=("text", "image")),
        ]
        await get_model_registry().update({"plus": models, "pro": models})
        captured = {}
        _patch_images_upstream(monkeypatch, captured=captured)
        with pytest.raises(openai.InternalServerError) as error:
            await sdk_client.with_options(max_retries=0).images.edit(
                model=IMAGE_MODEL,
                image=("input.png", _PNG_1X1_BYTES, "image/png"),
                prompt="add a border",
                extra_headers={"x-codex-turn-metadata": json.dumps({"model": IMAGE_HOST_MODEL})},
            )
        assert error.value.status_code == 503
        assert error.value.code == "image_host_unavailable"
        assert not captured

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("allowed", "preferred", "expected"),
        [
            ([IMAGE_MODEL, DEFAULT_MODEL], IMAGE_HOST_MODEL, DEFAULT_MODEL),
            ([IMAGE_MODEL, IMAGE_HOST_MODEL], DEFAULT_MODEL, IMAGE_HOST_MODEL),
        ],
    )
    async def test_codex_hint_cannot_expand_model_access(
        self, sdk_client, e2e_client, create_api_key, monkeypatch, allowed, preferred, expected
    ):
        key = await create_api_key(e2e_client, name="restricted", allowed_models=allowed)
        captured = {}
        _patch_images_upstream(monkeypatch, captured=captured)
        await sdk_client.with_options(api_key=key["key"]).images.generate(
            model=IMAGE_MODEL,
            prompt="a circle",
            extra_headers={"x-codex-turn-metadata": json.dumps({"model": preferred})},
        )
        assert captured["attempts"] == [expected]

    @pytest.mark.asyncio
    async def test_missing_snapshot_never_forwards_header_verbatim(self, sdk_client, monkeypatch):
        monkeypatch.setattr(get_model_registry(), "_snapshot", None)
        captured = {}
        _patch_images_upstream(monkeypatch, captured=captured)
        with pytest.raises(openai.InternalServerError) as error:
            await sdk_client.with_options(max_retries=0).images.generate(
                model=IMAGE_MODEL,
                prompt="a circle",
                extra_headers={"x-codex-turn-metadata": json.dumps({"model": IMAGE_HOST_MODEL})},
            )
        assert error.value.status_code == 503
        assert error.value.code == "image_host_unavailable"
        assert not captured
