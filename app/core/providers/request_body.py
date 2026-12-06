from __future__ import annotations

from collections.abc import MutableMapping
from typing import Any

from app.core.anthropic.oauth import ANTHROPIC_PROVIDER_NAME
from app.core.providers.abliteration import ABLITERATION_PROVIDER_NAME
from app.core.providers.abliteration_body import sanitize_abliteration_body
from app.core.providers.anthropic_strict_params import shape_strict_params
from app.core.providers.kimi import KIMI_PROVIDER_NAME
from app.core.providers.kimi_tool_changes import drop_tool_change_betas, flatten_tool_changes
from app.core.providers.kimi_tool_history import normalize_tool_history
from app.core.providers.openrouter import OPENROUTER_PROVIDER_NAME, map_openrouter_body
from app.core.providers.tool_call_sanitizer import sanitize_anthropic_body, sanitize_openai_chat_body


def prepare_provider_body(
    provider_name: str, model: str, body: dict[str, Any], headers: MutableMapping[str, str]
) -> dict[str, Any]:
    if provider_name == OPENROUTER_PROVIDER_NAME:
        body = map_openrouter_body(model, body)
    elif provider_name == KIMI_PROVIDER_NAME:
        drop_tool_change_betas(headers)
        body = normalize_tool_history(flatten_tool_changes(body))
    elif provider_name == ABLITERATION_PROVIDER_NAME:
        body = sanitize_abliteration_body(body)
    elif provider_name == ANTHROPIC_PROVIDER_NAME:
        body = shape_strict_params(model, body)
    body, _ = sanitize_anthropic_body(body)
    body, _ = sanitize_openai_chat_body(body)
    return body
