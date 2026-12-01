from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

COMMAND_TOOLS = frozenset({"run_command"})
MAX_OUTPUT_BYTES = 4096
KEEP_BYTES = 1900


def _is_antigravity(body: dict[str, Any]) -> bool:
    labels = body.get("labels")
    return isinstance(labels, dict) and labels.get("client") == "antigravity-cli"


def _cap(text: str) -> str | None:
    raw = text.encode()
    if len(raw) <= MAX_OUTPUT_BYTES:
        return None
    head = raw[:KEEP_BYTES].decode(errors="ignore")
    tail = raw[-KEEP_BYTES:].decode(errors="ignore")
    return (
        f"{head}\n[agent-lb kept the first and last {KEEP_BYTES} bytes of {len(raw)} bytes of command output."
        f" Send long output to a file and search it.]\n{tail}"
    )


def _cap_leaves(value: Any) -> tuple[Any, int]:
    if isinstance(value, str):
        capped = _cap(value)
        return (value, 0) if capped is None else (capped, len(value.encode()) - len(capped.encode()))
    if isinstance(value, dict):
        saved = 0
        for key, item in value.items():
            value[key], cut = _cap_leaves(item)
            saved += cut
        return value, saved
    if isinstance(value, list):
        saved = 0
        for index, item in enumerate(value):
            value[index], cut = _cap_leaves(item)
            saved += cut
        return value, saved
    return value, 0


def cap_command_output(body: dict[str, Any]) -> int:
    contents = body.get("contents")
    if not _is_antigravity(body) or not isinstance(contents, list):
        return 0
    saved = 0
    capped = 0
    for content in contents:
        parts = content.get("parts") if isinstance(content, dict) else None
        for part in parts if isinstance(parts, list) else ():
            response = part.get("functionResponse") if isinstance(part, dict) else None
            if not isinstance(response, dict) or response.get("name") not in COMMAND_TOOLS:
                continue
            if "response" not in response:
                continue
            response["response"], cut = _cap_leaves(response["response"])
            if cut:
                capped += 1
                saved += cut
    if capped:
        logger.info("gemini_command_output_capped results=%d saved_bytes=%d", capped, saved)
    return saved
