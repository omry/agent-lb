from __future__ import annotations

import asyncio
import json
import logging
from enum import Enum
from typing import Literal, TypedDict
from urllib.parse import urljoin

import aiohttp

from app.core.anthropic.identity import CLAUDE_CODE_IDENTITY
from app.core.anthropic.model_registry import AnthropicModel, parse_model_list_payload
from app.core.anthropic.oauth import ANTHROPIC_OAUTH_BETA
from app.core.clients.http import lease_http_session
from app.core.config.settings import get_settings

logger = logging.getLogger(__name__)

DEFAULT_PROBE_MODEL = "gpt-6.1-sol"
DEFAULT_ANTHROPIC_SUBSCRIPTION_CHECK_MODEL = "claude-haiku-5-5"
PROBE_REQUEST_TIMEOUT_SECONDS = 30.0
PROBE_CONNECT_TIMEOUT_SECONDS = 10.0


PROBE_NETWORK_FAILURE_STATUS = 0
_PROBE_ERROR_MESSAGE_LIMIT = 500


class AdaptiveThinking(TypedDict):
    type: Literal["adaptive"]


SUBSCRIPTION_REFUSED_MARKERS = ("oauth authentication is currently not allowed",)


class ProbeVerdict(str, Enum):
    HEALTHY = "healthy"
    UNSUBSCRIBED = "unsubscribed"
    DISCONNECTED = "disconnected"
    INCONCLUSIVE = "inconclusive"


def classify_probe_result(status: int, message: str | None) -> ProbeVerdict:

    if 200 <= status < 300:
        return ProbeVerdict.HEALTHY
    if status == 401:
        return ProbeVerdict.DISCONNECTED
    if status == 403 and message:
        lowered = message.lower()
        if any(marker in lowered for marker in SUBSCRIPTION_REFUSED_MARKERS):
            return ProbeVerdict.UNSUBSCRIBED
    return ProbeVerdict.INCONCLUSIVE


def _openai_backend_base() -> str:
    base = get_settings().upstream_base_url.rstrip("/")
    if "/backend-api" not in base:
        base = f"{base}/backend-api"
    return base


def _openai_auth_headers(access_token: str, chatgpt_account_id: str | None, *, accept: str) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {access_token}", "Accept": accept}
    if chatgpt_account_id and not chatgpt_account_id.startswith(("email_", "local_")):
        headers["chatgpt-account-id"] = chatgpt_account_id
    return headers


async def send_openai_probe(
    *,
    access_token: str,
    chatgpt_account_id: str | None,
    model: str,
) -> int:
    status, _code = await send_openai_probe_with_error_code(
        access_token=access_token,
        chatgpt_account_id=chatgpt_account_id,
        model=model,
    )
    return status


async def send_openai_probe_with_error_code(
    *,
    access_token: str,
    chatgpt_account_id: str | None,
    model: str,
) -> tuple[int, str | None]:

    url = f"{_openai_backend_base()}/codex/responses"
    headers = _openai_auth_headers(access_token, chatgpt_account_id, accept="text/event-stream")
    headers["Content-Type"] = "application/json"
    body = {
        "model": model,
        "instructions": "Respond with a single dot.",
        "input": [
            {
                "role": "user",
                "content": [{"type": "input_text", "text": "."}],
            }
        ],
        "stream": True,
        "store": False,
    }
    timeout = aiohttp.ClientTimeout(
        total=PROBE_REQUEST_TIMEOUT_SECONDS,
        sock_connect=PROBE_CONNECT_TIMEOUT_SECONDS,
    )
    try:
        async with lease_http_session() as session:
            async with session.post(url, headers=headers, json=body, timeout=timeout) as resp:
                if resp.status >= 400:
                    return resp.status, await read_probe_error_code(resp)
                return resp.status, None
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        logger.warning(
            "Probe upstream request failed account=%s error=%s",
            chatgpt_account_id,
            exc,
        )
        return PROBE_NETWORK_FAILURE_STATUS, None


async def send_openai_auth_check(*, access_token: str, chatgpt_account_id: str | None) -> int:

    url = f"{_openai_backend_base()}/wham/usage"
    headers = _openai_auth_headers(access_token, chatgpt_account_id, accept="application/json")
    timeout = aiohttp.ClientTimeout(
        total=PROBE_REQUEST_TIMEOUT_SECONDS,
        sock_connect=PROBE_CONNECT_TIMEOUT_SECONDS,
    )
    try:
        async with lease_http_session() as session:
            async with session.get(url, headers=headers, timeout=timeout) as resp:
                return resp.status
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        logger.warning(
            "Probe auth check failed account=%s error=%s",
            chatgpt_account_id,
            exc,
        )
        return PROBE_NETWORK_FAILURE_STATUS


async def send_messages_probe(
    *,
    access_token: str,
    base_url: str,
    model: str,
    max_tokens: int = 4,
    thinking: AdaptiveThinking | None = None,
    account_id: str | None = None,
) -> tuple[int, str | None]:
    settings = get_settings()
    url = urljoin(base_url.rstrip("/") + "/", "v1/messages")
    headers = {
        "Authorization": f"Bearer {access_token}",
        "anthropic-version": settings.anthropic_version,
        "anthropic-beta": ANTHROPIC_OAUTH_BETA,
        "content-type": "application/json",
        "accept": "application/json",
    }
    body = {
        "model": model,
        "max_tokens": max_tokens,
        "system": [{"type": "text", "text": CLAUDE_CODE_IDENTITY}],
        "messages": [{"role": "user", "content": "Reply OK only."}],
        "stream": False,
    }
    if thinking is not None:
        body["thinking"] = thinking
    timeout = aiohttp.ClientTimeout(
        total=PROBE_REQUEST_TIMEOUT_SECONDS,
        connect=PROBE_CONNECT_TIMEOUT_SECONDS,
    )
    try:
        async with lease_http_session() as session:
            async with session.post(url, headers=headers, json=body, timeout=timeout) as resp:
                if account_id is not None:
                    from app.modules.usage.anthropic_live_quota import observe_anthropic_quota

                    await observe_anthropic_quota(account_id, resp.headers)
                if resp.status >= 400:
                    return resp.status, await read_probe_error(resp)
                return resp.status, None
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        logger.warning("Anthropic subscription check failed error=%s", exc)
        return PROBE_NETWORK_FAILURE_STATUS, str(exc)


async def fetch_anthropic_models(*, access_token: str, base_url: str) -> tuple[int, list[AnthropicModel]]:

    settings = get_settings()
    url = urljoin(base_url.rstrip("/") + "/", "v1/models?limit=1000")
    headers = {
        "Authorization": f"Bearer {access_token}",
        "anthropic-version": settings.anthropic_version,
        "anthropic-beta": ANTHROPIC_OAUTH_BETA,
        "accept": "application/json",
    }
    timeout = aiohttp.ClientTimeout(total=PROBE_REQUEST_TIMEOUT_SECONDS, connect=PROBE_CONNECT_TIMEOUT_SECONDS)
    try:
        async with lease_http_session() as session:
            async with session.get(url, headers=headers, timeout=timeout) as resp:
                if resp.status >= 400:
                    return resp.status, []
                payload = await resp.json(content_type=None)
                status = resp.status
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
        logger.warning("Anthropic model list failed error=%s", type(exc).__name__)
        return PROBE_NETWORK_FAILURE_STATUS, []
    try:
        return status, parse_model_list_payload(payload).data
    except ValueError:
        logger.warning("Anthropic model list payload did not parse")
        return PROBE_NETWORK_FAILURE_STATUS, []


async def list_anthropic_models(*, access_token: str, base_url: str) -> tuple[int, list[str]]:
    status, models = await fetch_anthropic_models(access_token=access_token, base_url=base_url)
    return status, [model.id for model in models]


async def read_probe_error_code(resp: aiohttp.ClientResponse) -> str | None:

    try:
        raw = await resp.read()
        parsed = json.loads(raw) if raw else None
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return None
    error = parsed.get("error") if isinstance(parsed, dict) else None
    if not isinstance(error, dict):
        return None
    code = error.get("code") or error.get("type")
    return str(code)[:80] if code is not None else None


async def read_probe_error(resp: aiohttp.ClientResponse) -> str:
    raw = await resp.read()
    text = raw.decode("utf-8", errors="replace").strip() if raw else ""
    if not text:
        return f"Subscription check returned HTTP {resp.status}"
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        message = text
    else:
        error = parsed.get("error") if isinstance(parsed, dict) else None
        if isinstance(error, dict):
            message_value = error.get("message") or error.get("type")
            message = str(message_value) if message_value is not None else text
        else:
            message = text
    if len(message) > _PROBE_ERROR_MESSAGE_LIMIT:
        return message[: _PROBE_ERROR_MESSAGE_LIMIT - 1] + "..."
    return message
