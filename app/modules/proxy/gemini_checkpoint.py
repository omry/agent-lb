from __future__ import annotations

import json
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

logger = logging.getLogger(__name__)

CONTINUE_TEXT = "Continue"
MAX_STORED_BYTES = 192 * 1024 * 1024
MAX_RESTORED_BYTES = 8 * 1024 * 1024
STORED_TTL_SECONDS = 3600.0


def _dumps(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def _antigravity_cascade(body: dict[str, Any]) -> str | None:
    labels = body.get("labels")
    if not isinstance(labels, dict) or labels.get("client") != "antigravity-cli":
        return None
    cascade = labels.get("cascade_id")
    return cascade.strip() if isinstance(cascade, str) and cascade.strip() else None


def _is_continue(content: object) -> bool:
    if not isinstance(content, dict) or content.get("role", "user") != "user":
        return False
    parts = content.get("parts")
    return (
        isinstance(parts, list)
        and len(parts) == 1
        and isinstance(parts[0], dict)
        and set(parts[0]) == {"text"}
        and isinstance(parts[0]["text"], str)
        and parts[0]["text"].strip() == CONTINUE_TEXT
    )


@dataclass(slots=True)
class _Stored:
    at: float
    frame: bytes
    items: list[bytes]
    size: int


class CheckpointPrefix:
    def __init__(self, *, max_bytes: int = MAX_STORED_BYTES, ttl_seconds: float = STORED_TTL_SECONDS) -> None:
        self._stored: OrderedDict[str, _Stored] = OrderedDict()
        self._bytes = 0
        self._max_bytes = max_bytes
        self._ttl = ttl_seconds

    def apply(self, scope: str, body: dict[str, Any]) -> int:
        cascade = _antigravity_cascade(body)
        contents = body.get("contents")
        if not cascade or not isinstance(contents, list) or not contents or not body.get("tools"):
            return 0
        key = f"{scope}:{cascade}"
        frame = _dumps([body.get("systemInstruction"), body.get("tools")])
        items = [_dumps(item) for item in contents]
        now = time.monotonic()
        self._expire(now)
        previous = self._stored.get(key)
        if previous is not None and _is_continue(contents[0]) and previous.frame == frame:
            restored = self._restore(previous.items, items)
            if restored:
                body["contents"] = [json.loads(item) for item in previous.items[:restored]] + contents[1:]
                logger.info(
                    "gemini_checkpoint_prefix_restored cascade=%s restored_items=%d kept_items=%d",
                    sha256(cascade.encode()).hexdigest()[:12],
                    restored,
                    len(contents) - 1,
                )
                return sum(len(item) for item in previous.items[:restored])
            return 0
        self._put(key, _Stored(now, frame, items, len(frame) + sum(len(item) for item in items)))
        return 0

    @staticmethod
    def _restore(previous: list[bytes], current: list[bytes]) -> int:
        kept = current[1:]
        if not kept:
            return 0
        for start in range(1, len(previous)):
            overlap = len(previous) - start
            if previous[start] == kept[0] and kept[:overlap] == previous[start:]:
                if len(kept) <= overlap:
                    return 0
                size = sum(len(item) for item in previous[:start]) + sum(len(item) for item in kept)
                return start if size <= MAX_RESTORED_BYTES else 0
        return 0

    def _put(self, key: str, entry: _Stored) -> None:
        if entry.size > min(self._max_bytes, MAX_RESTORED_BYTES):
            return
        old = self._stored.pop(key, None)
        if old is not None:
            self._bytes -= old.size
        self._stored[key] = entry
        self._bytes += entry.size
        while self._bytes > self._max_bytes and self._stored:
            _, evicted = self._stored.popitem(last=False)
            self._bytes -= evicted.size

    def _expire(self, now: float) -> None:
        while self._stored:
            key, oldest = next(iter(self._stored.items()))
            if now - oldest.at <= self._ttl:
                return
            self._stored.pop(key)
            self._bytes -= oldest.size
