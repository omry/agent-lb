from __future__ import annotations

import json
from hashlib import sha256
from typing import Any

from app.core.utils.client_session import get_thread_id
from app.modules.proxy.gemini_system_prefix import stabilize_system_text

_TITLE_PREFIX = "You are a conversation title generator."
_RATER_PREFIX = "You are a safety and security rater overseeing Jetski, an AI agent."
_TRAJECTORY_START = "<JETSKI_TRAJECTORY>"
_TRAJECTORY_END = "</JETSKI_TRAJECTORY>"
_RATER_ANCHOR_LIMIT = 2048
_RATER_UNCLOSED_ANCHOR_LIMIT = 16384


def _digest(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()[:32]


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        parts = content.get("parts")
        if isinstance(parts, list):
            return "".join(
                part["text"] for part in parts if isinstance(part, dict) and isinstance(part.get("text"), str)
            )
    return ""


def _rater_anchor(text: str) -> str:
    start = text.find(_TRAJECTORY_START)
    if start == -1:
        return text[:_RATER_ANCHOR_LIMIT]
    rest = text[start + len(_TRAJECTORY_START) :]
    end = rest.find(_TRAJECTORY_END)
    if end != -1:
        rest = rest[:end]
    for open_tag, close_tag in (
        ("<JETSKI_USER>", "</JETSKI_USER>"),
        ("<INITIAL_USER_REQUEST>", "</INITIAL_USER_REQUEST>"),
    ):
        begin = rest.find(open_tag)
        if begin != -1:
            tail = rest[begin:]
            finish = tail.find(close_tag)
            if finish != -1:
                anchor = tail[: finish + len(close_tag)].strip()
                if anchor:
                    return anchor
            anchor = tail.strip()
            if anchor:
                return anchor[:_RATER_UNCLOSED_ANCHOR_LIMIT]
    pos = rest.find("</STEP_")
    if pos != -1:
        anchor = rest[:pos].strip()
        if anchor:
            return anchor[:_RATER_ANCHOR_LIMIT]
    return rest.strip()[:_RATER_ANCHOR_LIMIT] or text[:_RATER_ANCHOR_LIMIT]


def _auxiliary_key(model: str, body: dict[str, Any]) -> str | None:
    system = stabilize_system_text(_text(body.get("systemInstruction", body.get("system_instruction"))))
    if system.startswith(_TITLE_PREFIX):
        return f"gemini:{model}:title:{_digest(system)}"
    contents = body.get("contents")
    if isinstance(contents, list) and len(contents) == 1:
        text = _text(contents[0])
        if text.startswith(_RATER_PREFIX):
            return f"gemini:{model}:rater:{_digest(_rater_anchor(text))}"
    return None


def _first_turn(body: dict[str, Any]) -> str | None:
    system = stabilize_system_text(_text(body.get("systemInstruction", body.get("system_instruction"))))
    contents = body.get("contents")
    turns = contents if isinstance(contents, list) else []
    first_user = next(
        (
            _text(item)
            for item in turns
            if isinstance(item, dict) and item.get("role", "user") == "user" and _text(item)
        ),
        "",
    )
    if not first_user:
        return None
    return json.dumps([system, first_user], ensure_ascii=False, separators=(",", ":"))


def _cascade_id(body: dict[str, Any]) -> str | None:
    labels = body.get("labels")
    if isinstance(labels, dict):
        for key in ("cascade_id", "cascadeId"):
            value = labels.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    for key in ("cascade_id", "cascadeId"):
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def gemini_sticky_key(model: str, body: dict[str, Any], *, cascade_id: str | None = None) -> str | None:
    thread = get_thread_id()
    if thread:
        return f"gemini:{model}:thread:{_digest(thread)}"
    cascade = (cascade_id.strip() if isinstance(cascade_id, str) and cascade_id.strip() else None) or _cascade_id(body)
    if cascade:
        return f"gemini:{model}:cascade:{_digest(cascade)}"
    session = body.get("sessionId", body.get("session_id"))
    if isinstance(session, str) and session.strip():
        return f"gemini:{model}:session:{_digest(session.strip())}"
    auxiliary = _auxiliary_key(model, body)
    if auxiliary is not None:
        return auxiliary
    material = _first_turn(body)
    return f"gemini:{model}:derived:{_digest(material)}" if material else None
