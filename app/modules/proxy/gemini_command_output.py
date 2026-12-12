from __future__ import annotations

import logging
from typing import Any

from app.core.config.settings import get_settings

logger = logging.getLogger(__name__)

_CMD_NOTICE = "of command output. Send long output to a file and search it."
_READ_NOTICE = "of thread read output. Page with beforePosition/afterPosition or maxCharsPerItem."
_HISTORICAL_NOTICE = "of earlier tool output. Full receipt is preserved in saved history."
TOOL_OUTPUT_CAPS: dict[str, tuple[int, int, str]] = {
    "run_command": (4096, 1900, _CMD_NOTICE),
    "t3_thread_read": (16384, 7800, _READ_NOTICE),
    "mcp_t3-code_t3_thread_read": (16384, 7800, _READ_NOTICE),
}
HISTORICAL_TOOL_OUTPUT_CAP: tuple[int, int, str] = (16384, 7800, _HISTORICAL_NOTICE)
_SKIP_KEYS = frozenset({"image_url", "file_data", "inlineData", "inline_data"})


def _is_antigravity(body: dict[str, Any]) -> bool:
    labels = body.get("labels")
    return isinstance(labels, dict) and labels.get("client") == "antigravity-cli"


_SYS_OPEN = "<SYSTEM_MESSAGE>"
_SYS_CLOSE = "</SYSTEM_MESSAGE>"


def _split_trailing_system_messages(text: str) -> tuple[str, str]:
    end = len(text)
    cut = end
    while True:
        trimmed = text[:cut].rstrip()
        if not trimmed.endswith(_SYS_CLOSE):
            break
        open_idx = trimmed.rfind(_SYS_OPEN)
        if open_idx == -1:
            break
        inner = trimmed[open_idx + len(_SYS_OPEN) : len(trimmed) - len(_SYS_CLOSE)]
        if _SYS_CLOSE in inner:
            break
        cut = open_idx
    if cut == end:
        return text, ""
    body_end = cut
    while body_end > 0 and text[body_end - 1] in " \t\r\n":
        body_end -= 1
    return text[:body_end], text[body_end:]


def _cap(text: str, max_bytes: int, keep_bytes: int, notice: str) -> str | None:
    body, suffix = _split_trailing_system_messages(text)
    raw = body.encode()
    if len(raw) <= max_bytes:
        return None
    head = raw[:keep_bytes].decode(errors="ignore")
    tail = raw[-keep_bytes:].decode(errors="ignore")
    return f"{head}\n[agent-lb kept the first and last {keep_bytes} bytes of {len(raw)} bytes {notice}]\n{tail}{suffix}"


def cap_text_leaves(value: Any, max_bytes: int, keep_bytes: int, notice: str) -> tuple[Any, int]:
    if isinstance(value, str):
        capped = _cap(value, max_bytes, keep_bytes, notice)
        return (value, 0) if capped is None else (capped, len(value.encode()) - len(capped.encode()))
    if isinstance(value, dict):
        saved = 0
        for key, item in value.items():
            if key in _SKIP_KEYS:
                continue
            value[key], cut = cap_text_leaves(item, max_bytes, keep_bytes, notice)
            saved += cut
        return value, saved
    if isinstance(value, list):
        saved = 0
        for index, item in enumerate(value):
            value[index], cut = cap_text_leaves(item, max_bytes, keep_bytes, notice)
            saved += cut
        return value, saved
    return value, 0


def cap_command_output(body: dict[str, Any]) -> int:
    contents = body.get("contents")
    if not isinstance(contents, list):
        return 0
    is_antigravity = _is_antigravity(body)
    retroactive = get_settings().gemini_retroactive_tool_output_cap_enabled
    last_model_idx = max(
        (idx for idx, content in enumerate(contents) if isinstance(content, dict) and content.get("role") == "model"),
        default=-1,
    )
    saved = 0
    capped = 0
    for idx, content in enumerate(contents):
        parts = content.get("parts") if isinstance(content, dict) else None
        for part in parts if isinstance(parts, list) else ():
            response = part.get("functionResponse") if isinstance(part, dict) else None
            if not isinstance(response, dict) or "response" not in response:
                continue
            limits = TOOL_OUTPUT_CAPS.get(response.get("name", "")) if is_antigravity else None
            if limits is None and retroactive and idx < last_model_idx:
                limits = HISTORICAL_TOOL_OUTPUT_CAP
            if limits is None:
                continue
            response["response"], cut = cap_text_leaves(response["response"], *limits)
            if cut:
                capped += 1
                saved += cut
    if capped:
        logger.info("gemini_command_output_capped results=%d saved_bytes=%d", capped, saved)
    return saved
