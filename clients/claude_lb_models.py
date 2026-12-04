from __future__ import annotations

import json
import urllib.parse

from claude_lb_common import (  # pyrefly: ignore[missing-import]
    CCGPT_HAIKU_MODEL_NAME,
    CCGPT_MODE,
    CCGPT_MODEL_NAME,
    CCGPT_SMALL_FAST_MODEL,
)


class CcgptModelViolation(ValueError):
    pass


def ccgpt_upstream_request(path: str, body: bytes | None = None) -> tuple[str, bytes | None]:
    if not CCGPT_MODE:
        return path, body
    parsed = urllib.parse.urlsplit(path)
    if parsed.scheme or parsed.netloc:
        return path, body
    exact_paths = {
        "/v1/messages",
        "/v1/messages/",
        "/v1/messages/count_tokens",
        "/v1/messages/count_tokens/",
    }
    if parsed.path not in exact_paths:
        return path, body
    normalized = parsed.path[:-1] if parsed.path.endswith("/") else parsed.path
    suffix = path[len(parsed.path) :]
    trailing_slash = "/" if parsed.path.endswith("/") else ""
    if normalized == "/v1/messages/count_tokens":
        return f"/v1/ccgpt/messages/count_tokens{trailing_slash}{suffix}", body
    payload = _parse_json_object(body)
    requested = payload.get("model") if payload is not None else None
    if not isinstance(requested, str) or not requested:
        raise CcgptModelViolation("CCGPT only permits GPT models; rejected Messages request for missing model")
    if CCGPT_MODEL_NAME.match(requested):
        return f"/v1/ccgpt/messages{trailing_slash}{suffix}", body
    if CCGPT_HAIKU_MODEL_NAME.match(requested) and payload is not None:
        rewritten = dict(payload)
        rewritten["model"] = CCGPT_SMALL_FAST_MODEL
        return f"/v1/ccgpt/messages{trailing_slash}{suffix}", json.dumps(rewritten).encode()
    raise CcgptModelViolation(f"CCGPT only permits GPT models; rejected Messages request for {requested}")


def _parse_json_object(body: bytes | None) -> dict[str, object] | None:
    if not body:
        return None
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None
