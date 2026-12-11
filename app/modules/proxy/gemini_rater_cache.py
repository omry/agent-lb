from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

logger = logging.getLogger(__name__)

_RATER_PREFIX = "You are a safety and security rater overseeing Jetski, an AI agent."
_TRAJECTORY_START = "<JETSKI_TRAJECTORY>"
_TRAJECTORY_END = "</JETSKI_TRAJECTORY>"
_USER_TAGS = ("<JETSKI_USER>", "<INITIAL_USER_REQUEST>")
_PENDING_TAG = "<PENDING_TOOL_CALL>"
_STEP_CLOSE = "</STEP_"
_ACK_TEXT = "Continue."
_MIN_STABLE_CHARS = 1024
_PROMOTE_DELTA_CHARS = 16384
_MAX_CHUNKS = 24
_TTL_SECONDS = 3600.0
_MAX_SESSIONS = 2048
_PROBE_OFFSETS = (128, 384, 768, 1536, 4096, 16384, 65536)


def _stable_cut(text: str, traj_end: int) -> int:
    pending = text.rfind(_PENDING_TAG, 0, traj_end)
    limit = pending if pending > 0 else traj_end
    close = text.rfind(_STEP_CLOSE, 0, limit)
    if close > 0:
        gt = text.find(">", close, limit)
        if gt != -1 and gt + 1 >= _MIN_STABLE_CHARS:
            return gt + 1
    if limit >= _MIN_STABLE_CHARS:
        return limit
    return traj_end


@dataclass(slots=True)
class _RaterChain:
    chunks: list[tuple[int, str]]
    probes: list[tuple[int, str]]
    last_used: float


def _digest(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()[:32]


def _probes(text: str, limit: int) -> list[tuple[int, str]]:
    return [(off, _digest(text[:off])) for off in _PROBE_OFFSETS if off <= limit]


def _first_mismatch(text: str, limit: int, probes: list[tuple[int, str]]) -> int:
    for off, expected in probes:
        if off > limit or _digest(text[:off]) != expected:
            return off
    return limit


def _single_text_turn(body: dict[str, Any]) -> tuple[str | None, str]:
    if body.get("systemInstruction") or body.get("tools") or body.get("cachedContent"):
        return None, "extra_top_field"
    contents = body.get("contents")
    if not isinstance(contents, list) or len(contents) != 1:
        return None, f"contents_len={len(contents) if isinstance(contents, list) else -1}"
    turn = contents[0]
    if not isinstance(turn, dict) or turn.get("role", "user") != "user":
        return None, "non_user_turn"
    parts = turn.get("parts")
    if not isinstance(parts, list) or len(parts) != 1:
        return None, f"parts_len={len(parts) if isinstance(parts, list) else -1}"
    part = parts[0]
    if not isinstance(part, dict) or list(part.keys()) != ["text"]:
        return None, f"part_keys={sorted(part.keys()) if isinstance(part, dict) else 'bad'}"
    text = part.get("text")
    return (text, "ok") if isinstance(text, str) else (None, "non_str_text")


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
        text, reason = _single_text_turn(body)
        if text is None:
            if ":rater:" in session_key:
                logger.info("gemini_rater_cache_skipped key=%s reason=%s", session_key[-12:], reason)
            return False
        if not text.startswith(_RATER_PREFIX):
            return False
        traj_end = text.find(_TRAJECTORY_END)
        if traj_end <= 0:
            logger.info("gemini_rater_cache_skipped key=%s reason=no_traj_end", session_key[-12:])
            return False
        stable_end = _stable_cut(text, traj_end)
        now = time.time()
        chain = self._chains.get(session_key)
        kept: list[tuple[int, str]] = []
        had_chain = chain is not None and (now - chain.last_used) < _TTL_SECONDS
        if had_chain and chain is not None:
            prev = 0
            for end_offset, expected in chain.chunks:
                if end_offset <= stable_end and _digest(text[prev:end_offset]) == expected:
                    kept.append((end_offset, expected))
                    prev = end_offset
                else:
                    break
        reused = len(kept)
        covered = kept[-1][0] if kept else 0
        if covered == 0:
            if had_chain and chain is not None:
                mismatch = _first_mismatch(text, stable_end, chain.probes)
                traj_start = text.find(_TRAJECTORY_START)
                user_start = next((pos for tag in _USER_TAGS if (pos := text.find(tag)) != -1), -1)
                logger.info(
                    "gemini_rater_cache_reset key=%s mismatch_le=%s prev_end=%s stable_end=%s "
                    "traj_start=%s user_start=%s traj_end=%s",
                    session_key[-12:],
                    mismatch,
                    chain.chunks[0][0] if chain.chunks else 0,
                    stable_end,
                    traj_start,
                    user_start,
                    traj_end,
                )
            kept = [(stable_end, _digest(text[:stable_end]))]
        elif stable_end - covered >= _PROMOTE_DELTA_CHARS and len(kept) < _MAX_CHUNKS:
            kept.append((stable_end, _digest(text[covered:stable_end])))
        self._prune(now)
        self._chains[session_key] = _RaterChain(chunks=kept, probes=_probes(text, stable_end), last_used=now)
        turns: list[dict[str, Any]] = []
        prev = 0
        for end_offset, _ in kept:
            turns.append({"role": "user", "parts": [{"text": text[prev:end_offset]}]})
            turns.append({"role": "model", "parts": [{"text": _ACK_TEXT}]})
            prev = end_offset
        turns.append({"role": "user", "parts": [{"text": text[prev:]}]})
        body["contents"] = turns
        logger.info(
            "gemini_rater_cache_applied key=%s reused=%s chunks=%s covered=%s traj_end=%s total=%s",
            session_key[-12:],
            reused,
            len(kept),
            covered,
            traj_end,
            len(text),
        )
        return True
