from __future__ import annotations

import time
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

_RATER_PREFIX = "You are a safety and security rater overseeing Jetski, an AI agent."
_TRAJECTORY_END = "</JETSKI_TRAJECTORY>"
_ACK_TEXT = "Continue."
_PROMOTE_DELTA_CHARS = 16384
_MAX_CHUNKS = 24
_TTL_SECONDS = 3600.0
_MAX_SESSIONS = 2048


@dataclass(slots=True)
class _RaterChain:
    chunks: list[tuple[int, str]]
    last_used: float


def _digest(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()[:32]


def _single_text_turn(body: dict[str, Any]) -> str | None:
    if body.get("systemInstruction") or body.get("tools") or body.get("cachedContent"):
        return None
    contents = body.get("contents")
    if not isinstance(contents, list) or len(contents) != 1:
        return None
    turn = contents[0]
    if not isinstance(turn, dict) or turn.get("role", "user") != "user":
        return None
    parts = turn.get("parts")
    if not isinstance(parts, list) or len(parts) != 1:
        return None
    part = parts[0]
    if not isinstance(part, dict) or list(part.keys()) != ["text"]:
        return None
    text = part.get("text")
    return text if isinstance(text, str) else None


class GeminiRaterCache:
    def __init__(self) -> None:
        self._chains: dict[str, _RaterChain] = {}

    def _prune(self, now: float) -> None:
        if len(self._chains) < _MAX_SESSIONS:
            return
        cutoff = now - _TTL_SECONDS
        self._chains = {key: chain for key, chain in self._chains.items() if chain.last_used >= cutoff}
        if len(self._chains) >= _MAX_SESSIONS:
            ordered = sorted(self._chains.items(), key=lambda item: item[1].last_used, reverse=True)
            self._chains = dict(ordered[: _MAX_SESSIONS // 2])

    def apply(self, session_key: str | None, body: dict[str, Any]) -> bool:
        if not session_key:
            return False
        text = _single_text_turn(body)
        if text is None or not text.startswith(_RATER_PREFIX):
            return False
        traj_end = text.find(_TRAJECTORY_END)
        if traj_end <= 0:
            return False
        now = time.time()
        chain = self._chains.get(session_key)
        kept: list[tuple[int, str]] = []
        if chain is not None and (now - chain.last_used) < _TTL_SECONDS:
            prev = 0
            for end_offset, expected in chain.chunks:
                if end_offset <= traj_end and _digest(text[prev:end_offset]) == expected:
                    kept.append((end_offset, expected))
                    prev = end_offset
                else:
                    break
        covered = kept[-1][0] if kept else 0
        if covered == 0:
            kept = [(traj_end, _digest(text[:traj_end]))]
        elif traj_end - covered >= _PROMOTE_DELTA_CHARS and len(kept) < _MAX_CHUNKS:
            kept.append((traj_end, _digest(text[covered:traj_end])))
        self._prune(now)
        self._chains[session_key] = _RaterChain(chunks=kept, last_used=now)
        turns: list[dict[str, Any]] = []
        prev = 0
        for end_offset, _ in kept:
            turns.append({"role": "user", "parts": [{"text": text[prev:end_offset]}]})
            turns.append({"role": "model", "parts": [{"text": _ACK_TEXT}]})
            prev = end_offset
        turns.append({"role": "user", "parts": [{"text": text[prev:]}]})
        body["contents"] = turns
        return True
