from __future__ import annotations

import logging
from collections import Counter
from typing import Any

from app.core.metrics import prometheus as prom

logger = logging.getLogger(__name__)

_SYNTHETIC_CANCELED_TEMPLATE = (
    "Tool call '{name}' (id: {call_id}) was canceled or interrupted before returning a result."
)
_SYNTHETIC_CANCELED_NO_ID_TEMPLATE = (
    "Tool call '{name}' was canceled or interrupted before returning a result."
)

_RESPONSES_TOOL_CALL_OUTPUT_TYPES: dict[str, str] = {
    "function_call": "function_call_output",
    "custom_tool_call": "custom_tool_call_output",
}
_RESPONSES_TOOL_OUTPUT_TYPES = frozenset(_RESPONSES_TOOL_CALL_OUTPUT_TYPES.values())
_RESPONSES_TOOL_PAUSE_ITEM_TYPES = frozenset({"function_call", "custom_tool_call", "mcp_approval_request"})
_RESPONSES_BOUNDARY_ROLES = frozenset({"user", "assistant", "system", "developer"})


def responses_event_has_tool_pause(ev_payload: Any) -> bool:
    if not isinstance(ev_payload, dict):
        return False
    item = ev_payload.get("item")
    if isinstance(item, dict) and item.get("type") in _RESPONSES_TOOL_PAUSE_ITEM_TYPES:
        return True
    response = ev_payload.get("response")
    output = response.get("output") if isinstance(response, dict) else None
    return isinstance(output, list) and any(
        isinstance(entry, dict) and entry.get("type") in _RESPONSES_TOOL_PAUSE_ITEM_TYPES for entry in output
    )


def _synthetic_result_text(name: str | None, call_id: str | None) -> str:
    label = name or "tool"
    if call_id:
        return _SYNTHETIC_CANCELED_TEMPLATE.format(name=label, call_id=call_id)
    return _SYNTHETIC_CANCELED_NO_ID_TEMPLATE.format(name=label)


def _record_patched(protocol: str, count: int) -> None:
    if count <= 0:
        return
    logger.info("tool_call_sanitizer_patched protocol=%s patched=%d", protocol, count)
    counter = getattr(prom, "tool_call_sanitizer_patched_total", None)
    if counter is not None:
        counter.labels(protocol=protocol).inc(count)


def _non_empty_str(value: Any) -> str | None:
    if isinstance(value, str) and value:
        return value
    return None


def sanitize_anthropic_messages(messages: list[Any]) -> tuple[list[Any], int]:
    if not messages:
        return messages, 0

    result: list[Any] = []
    patched = 0
    index = 0
    total = len(messages)

    while index < total:
        msg = messages[index]
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            result.append(msg)
            index += 1
            continue

        content = msg.get("content")
        if not isinstance(content, list):
            result.append(msg)
            index += 1
            continue

        tool_uses: list[tuple[str, str | None]] = []
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            tool_use_id = _non_empty_str(block.get("id"))
            if tool_use_id is not None:
                tool_uses.append((tool_use_id, _non_empty_str(block.get("name"))))

        if not tool_uses:
            result.append(msg)
            index += 1
            continue

        next_msg = messages[index + 1] if index + 1 < total else None
        if isinstance(next_msg, dict) and next_msg.get("role") == "user":
            next_content = next_msg.get("content")
            existing_ids: set[str] = set()
            if isinstance(next_content, list):
                for block in next_content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        tid = _non_empty_str(block.get("tool_use_id"))
                        if tid is not None:
                            existing_ids.add(tid)

            missing = [(tid, name) for tid, name in tool_uses if tid not in existing_ids]
            result.append(msg)
            if not missing:
                result.append(next_msg)
            else:
                synthetic_blocks = [
                    {
                        "type": "tool_result",
                        "tool_use_id": tid,
                        "content": _synthetic_result_text(name, tid),
                        "is_error": True,
                    }
                    for tid, name in missing
                ]
                patched += len(synthetic_blocks)
                if isinstance(next_content, list):
                    merged_content: list[Any] = [*synthetic_blocks, *next_content]
                elif isinstance(next_content, str) and next_content:
                    merged_content = [*synthetic_blocks, {"type": "text", "text": next_content}]
                else:
                    merged_content = synthetic_blocks
                patched_next = dict(next_msg)
                patched_next["content"] = merged_content
                result.append(patched_next)
            index += 2
            continue

        synthetic_blocks = [
            {
                "type": "tool_result",
                "tool_use_id": tid,
                "content": _synthetic_result_text(name, tid),
                "is_error": True,
            }
            for tid, name in tool_uses
        ]
        patched += len(synthetic_blocks)
        result.append(msg)
        result.append({"role": "user", "content": synthetic_blocks})
        index += 1

    if patched == 0:
        return messages, 0
    _record_patched("anthropic", patched)
    return result, patched


def sanitize_anthropic_body(body: dict[str, Any]) -> tuple[dict[str, Any], int]:
    messages = body.get("messages")
    if not isinstance(messages, list):
        return body, 0
    sanitized, patched = sanitize_anthropic_messages(messages)
    if patched == 0:
        return body, 0
    updated = dict(body)
    updated["messages"] = sanitized
    return updated, patched


def sanitize_openai_chat_messages(messages: list[Any]) -> tuple[list[Any], int]:
    if not messages:
        return messages, 0

    result: list[Any] = []
    patched = 0
    index = 0
    total = len(messages)

    while index < total:
        msg = messages[index]
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            result.append(msg)
            index += 1
            continue

        tool_calls = msg.get("tool_calls")
        if not isinstance(tool_calls, list) or not tool_calls:
            result.append(msg)
            index += 1
            continue

        expected: list[tuple[str, str | None]] = []
        for call in tool_calls:
            if not isinstance(call, dict):
                continue
            call_id = _non_empty_str(call.get("id"))
            if call_id is None:
                continue
            fn = call.get("function")
            fn_name = _non_empty_str(fn.get("name")) if isinstance(fn, dict) else _non_empty_str(call.get("name"))
            expected.append((call_id, fn_name))

        if not expected:
            result.append(msg)
            index += 1
            continue

        result.append(msg)
        scan = index + 1
        seen_ids: set[str] = set()
        while scan < total and isinstance(messages[scan], dict) and messages[scan].get("role") == "tool":
            tool_msg = messages[scan]
            result.append(tool_msg)
            tid = _non_empty_str(tool_msg.get("tool_call_id"))
            if tid is not None:
                seen_ids.add(tid)
            scan += 1

        for call_id, fn_name in expected:
            if call_id not in seen_ids:
                result.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": _synthetic_result_text(fn_name, call_id),
                    }
                )
                patched += 1

        index = scan

    if patched == 0:
        return messages, 0
    _record_patched("openai_chat", patched)
    return result, patched


def sanitize_openai_chat_body(body: dict[str, Any]) -> tuple[dict[str, Any], int]:
    messages = body.get("messages")
    if not isinstance(messages, list):
        return body, 0
    sanitized, patched = sanitize_openai_chat_messages(messages)
    if patched == 0:
        return body, 0
    updated = dict(body)
    updated["messages"] = sanitized
    return updated, patched


def _is_responses_boundary(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    if item.get("type") == "message":
        return True
    role = item.get("role")
    return isinstance(role, str) and role in _RESPONSES_BOUNDARY_ROLES


def sanitize_openai_responses_input(input_items: list[Any]) -> tuple[list[Any], int]:
    if not input_items:
        return input_items, 0

    future_output_indices: dict[str, list[int]] = {}
    for idx, item in enumerate(input_items):
        if not isinstance(item, dict):
            continue
        if item.get("type") in _RESPONSES_TOOL_OUTPUT_TYPES:
            cid = _non_empty_str(item.get("call_id"))
            if cid is not None:
                future_output_indices.setdefault(cid, []).append(idx)

    result: list[Any] = []
    pending: list[tuple[str, str, str | None]] = []
    pending_ids: set[str] = set()
    patched = 0

    def _has_later_output(call_id: str, after_index: int) -> bool:
        positions = future_output_indices.get(call_id)
        if not positions:
            return False
        return any(pos > after_index for pos in positions)

    def _flush_unresolved(current_index: int) -> None:
        nonlocal patched
        if not pending:
            return
        remaining: list[tuple[str, str, str | None]] = []
        for call_id, output_type, name in pending:
            if _has_later_output(call_id, current_index):
                remaining.append((call_id, output_type, name))
                continue
            result.append(
                {
                    "type": output_type,
                    "call_id": call_id,
                    "output": _synthetic_result_text(name, call_id),
                }
            )
            pending_ids.discard(call_id)
            patched += 1
        pending[:] = remaining

    for idx, item in enumerate(input_items):
        if isinstance(item, dict):
            item_type = item.get("type")
            if isinstance(item_type, str) and item_type in _RESPONSES_TOOL_CALL_OUTPUT_TYPES:
                call_id = _non_empty_str(item.get("call_id"))
                if call_id is not None and call_id not in pending_ids:
                    pending.append((call_id, _RESPONSES_TOOL_CALL_OUTPUT_TYPES[item_type], _non_empty_str(item.get("name"))))
                    pending_ids.add(call_id)
                result.append(item)
                continue
            if isinstance(item_type, str) and item_type in _RESPONSES_TOOL_OUTPUT_TYPES:
                call_id = _non_empty_str(item.get("call_id"))
                if call_id is not None and call_id in pending_ids:
                    pending[:] = [entry for entry in pending if entry[0] != call_id]
                    pending_ids.discard(call_id)
                result.append(item)
                continue
            if _is_responses_boundary(item):
                _flush_unresolved(idx - 1)
                result.append(item)
                continue
        result.append(item)

    _flush_unresolved(len(input_items))

    if patched == 0:
        return input_items, 0
    _record_patched("openai_responses", patched)
    return result, patched


def sanitize_openai_responses_payload(payload_dict: dict[str, Any]) -> tuple[dict[str, Any], int]:
    input_items = payload_dict.get("input")
    if not isinstance(input_items, list):
        return payload_dict, 0
    sanitized, patched = sanitize_openai_responses_input(input_items)
    if patched == 0:
        return payload_dict, 0
    updated = dict(payload_dict)
    updated["input"] = sanitized
    return updated, patched


def _gemini_synthetic_response_part(call_id: str | None, name: str) -> dict[str, Any]:
    response_body: dict[str, Any] = {
        "name": name,
        "response": {
            "error": _synthetic_result_text(name, call_id),
            "status": "canceled",
        },
    }
    if call_id is not None:
        response_body["id"] = call_id
    return {"functionResponse": response_body}


def sanitize_gemini_contents(contents: list[Any]) -> tuple[list[Any], int]:
    if not contents:
        return contents, 0

    result: list[Any] = []
    patched = 0
    index = 0
    total = len(contents)

    while index < total:
        turn = contents[index]
        if not isinstance(turn, dict) or turn.get("role") != "model":
            result.append(turn)
            index += 1
            continue

        parts = turn.get("parts")
        if not isinstance(parts, list):
            result.append(turn)
            index += 1
            continue

        calls: list[tuple[str | None, str]] = []
        for part in parts:
            if not isinstance(part, dict):
                continue
            fn_call = part.get("functionCall")
            if not isinstance(fn_call, dict):
                continue
            name = _non_empty_str(fn_call.get("name"))
            if name is not None:
                calls.append((_non_empty_str(fn_call.get("id")), name))

        if not calls:
            result.append(turn)
            index += 1
            continue

        next_turn = contents[index + 1] if index + 1 < total else None
        if isinstance(next_turn, dict) and next_turn.get("role") == "user":
            next_parts = next_turn.get("parts")
            seen_ids: set[str] = set()
            seen_name_counts: Counter[str] = Counter()
            if isinstance(next_parts, list):
                for part in next_parts:
                    if not isinstance(part, dict):
                        continue
                    fn_resp = part.get("functionResponse")
                    if not isinstance(fn_resp, dict):
                        continue
                    resp_id = _non_empty_str(fn_resp.get("id"))
                    if resp_id is not None:
                        seen_ids.add(resp_id)
                    resp_name = _non_empty_str(fn_resp.get("name"))
                    if resp_name is not None:
                        seen_name_counts[resp_name] += 1

            missing: list[tuple[str | None, str]] = []
            for call_id, name in calls:
                if call_id is not None:
                    if call_id in seen_ids:
                        continue
                    missing.append((call_id, name))
                elif seen_name_counts[name] > 0:
                    seen_name_counts[name] -= 1
                else:
                    missing.append((None, name))

            result.append(turn)
            if not missing:
                result.append(next_turn)
            else:
                synthetic_parts = [_gemini_synthetic_response_part(cid, name) for cid, name in missing]
                patched += len(synthetic_parts)
                patched_next = dict(next_turn)
                existing_parts = list(next_parts) if isinstance(next_parts, list) else []
                patched_next["parts"] = [*synthetic_parts, *existing_parts]
                result.append(patched_next)
            index += 2
            continue

        synthetic_parts = [_gemini_synthetic_response_part(cid, name) for cid, name in calls]
        patched += len(synthetic_parts)
        result.append(turn)
        result.append({"role": "user", "parts": synthetic_parts})
        index += 1

    if patched == 0:
        return contents, 0
    _record_patched("gemini", patched)
    return result, patched


def sanitize_gemini_body(body: dict[str, Any]) -> tuple[dict[str, Any], int]:
    contents = body.get("contents")
    if not isinstance(contents, list):
        return body, 0
    sanitized, patched = sanitize_gemini_contents(contents)
    if patched == 0:
        return body, 0
    updated = dict(body)
    updated["contents"] = sanitized
    return updated, patched
