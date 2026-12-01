from __future__ import annotations

import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

PRIVATE_APP_DIR = re.compile(r"antigravity-cli-runs/\d+")
SHARED_APP_DIR = "antigravity-cli"


def _is_antigravity(body: dict[str, Any]) -> bool:
    labels = body.get("labels")
    return isinstance(labels, dict) and labels.get("client") == "antigravity-cli"


def stabilize_system_instruction(body: dict[str, Any]) -> int:
    system = body.get("systemInstruction")
    parts = system.get("parts") if isinstance(system, dict) else None
    if not _is_antigravity(body) or not isinstance(parts, list):
        return 0
    saved = 0
    for part in parts:
        text = part.get("text") if isinstance(part, dict) else None
        if not isinstance(text, str) or "antigravity-cli-runs/" not in text:
            continue
        stable, count = PRIVATE_APP_DIR.subn(SHARED_APP_DIR, text)
        if count:
            part["text"] = stable
            saved += len(text.encode()) - len(stable.encode())
    if saved:
        logger.info("gemini_system_prefix_stabilized saved_bytes=%d", saved)
    return saved
