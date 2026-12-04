from __future__ import annotations

from typing import Any

_ALLOWED_CACHE_TTLS = frozenset({"5m", "1h"})
_CACHEABLE_BLOCK_TYPES = frozenset({"text", "image", "tool_use", "tool_result"})
_BLOCK_ALLOWED_KEYS: dict[str, frozenset[str]] = {
    "text": frozenset({"type", "text", "cache_control", "citations"}),
    "image": frozenset({"type", "source", "cache_control"}),
    "thinking": frozenset({"type", "thinking", "signature"}),
    "redacted_thinking": frozenset({"type", "data"}),
    "tool_use": frozenset({"type", "id", "name", "input", "cache_control", "caller"}),
    "tool_result": frozenset({"type", "tool_use_id", "content", "is_error", "cache_control"}),
    "tool_reference": frozenset({"type", "tool_name"}),
    "tool_addition": frozenset({"type", "tool"}),
}


def sanitize_abliteration_body(body: dict[str, Any]) -> dict[str, Any]:
    result = dict(body)
    if "cache_control" in result:
        normalized_top_cc = _normalize_cache_control(result["cache_control"])
        if normalized_top_cc is not None:
            result["cache_control"] = normalized_top_cc
        else:
            result.pop("cache_control", None)

    system = result.get("system")
    if isinstance(system, list):
        result["system"] = _sanitize_block_list(system)

    raw_tools = result.get("tools")
    tools: list[Any] | None = [_sanitize_tool_definition(tool) for tool in raw_tools] if isinstance(raw_tools, list) else None

    messages = result.get("messages")
    if isinstance(messages, list):
        folded_additions: list[dict[str, Any]] = []
        removed_tool_names: set[str] = set()
        kept_messages: list[Any] = []
        for message in messages:
            if not isinstance(message, dict) or not isinstance(message.get("content"), list):
                kept_messages.append(message)
                continue
            role = message.get("role")
            kept_blocks: list[Any] = []
            for block in message["content"]:
                if isinstance(block, dict):
                    kind = block.get("type")
                    if kind == "tool_removal":
                        removed_name = _removed_tool_name(block)
                        if removed_name is not None:
                            removed_tool_names.add(removed_name)
                        _promote_cache_control(kept_blocks, _normalize_cache_control(block.get("cache_control")))
                        continue
                    if kind == "tool_addition" and role != "system":
                        definition = _tool_addition_definition(block)
                        if definition is not None:
                            folded_additions.append(_sanitize_tool_definition(definition))
                        _promote_cache_control(kept_blocks, _normalize_cache_control(block.get("cache_control")))
                        continue
                sanitized_block, dropped_cc = _sanitize_block(block)
                kept_blocks.append(sanitized_block)
                if dropped_cc is not None:
                    _promote_cache_control(kept_blocks, dropped_cc)
            if kept_blocks:
                kept_messages.append({**message, "content": kept_blocks})
        result["messages"] = kept_messages
        if folded_additions or removed_tool_names:
            tools = _apply_tool_changes(tools or [], folded_additions, removed_tool_names)

    if tools is not None:
        result["tools"] = tools

    return result


def _normalize_cache_control(value: Any) -> dict[str, str] | None:
    if not isinstance(value, dict) or value.get("type") != "ephemeral":
        return None
    normalized: dict[str, str] = {"type": "ephemeral"}
    ttl = value.get("ttl")
    if isinstance(ttl, str) and ttl in _ALLOWED_CACHE_TTLS:
        normalized["ttl"] = ttl
    return normalized


def _promote_cache_control(blocks: list[Any], cache_control: dict[str, str] | None) -> None:
    if cache_control is None:
        return
    for index in range(len(blocks) - 1, -1, -1):
        block = blocks[index]
        if isinstance(block, dict) and block.get("type") in _CACHEABLE_BLOCK_TYPES:
            if "cache_control" not in block:
                blocks[index] = {**block, "cache_control": dict(cache_control)}
            return


def _sanitize_tool_definition(tool: Any) -> Any:
    if not isinstance(tool, dict) or "cache_control" not in tool:
        return tool
    normalized_cc = _normalize_cache_control(tool.get("cache_control"))
    if normalized_cc is not None:
        return {**tool, "cache_control": normalized_cc}
    return {key: val for key, val in tool.items() if key != "cache_control"}


def _sanitize_tool_addition(block: dict[str, Any]) -> dict[str, Any]:
    tool = block.get("tool")
    if isinstance(tool, dict) and isinstance(tool.get("definition"), dict):
        sanitized_def = _sanitize_tool_definition(tool["definition"])
        if sanitized_def is not tool["definition"]:
            tool = {**tool, "definition": sanitized_def}
    if tool is None:
        return {"type": "tool_addition"}
    return {"type": "tool_addition", "tool": tool}


def _sanitize_block(block: Any) -> tuple[Any, dict[str, str] | None]:
    if not isinstance(block, dict):
        return block, None
    kind = block.get("type")
    if kind == "tool_addition":
        dropped_cc = _normalize_cache_control(block.get("cache_control"))
        return _sanitize_tool_addition(block), dropped_cc
    allowed = _BLOCK_ALLOWED_KEYS.get(kind) if isinstance(kind, str) else None
    if allowed is None:
        if "cache_control" in block:
            dropped_cc = _normalize_cache_control(block.get("cache_control"))
            return {key: val for key, val in block.items() if key != "cache_control"}, dropped_cc
        return block, None
    dropped_cc = None
    sanitized: dict[str, Any] = {}
    for key, val in block.items():
        if key not in allowed:
            if key == "cache_control":
                dropped_cc = _normalize_cache_control(val)
            continue
        if key == "cache_control":
            normalized_cc = _normalize_cache_control(val)
            if normalized_cc is not None:
                sanitized["cache_control"] = normalized_cc
            continue
        if kind == "tool_result" and key == "content" and isinstance(val, list):
            sanitized["content"] = _sanitize_block_list(val)
            continue
        sanitized[key] = val
    return sanitized, dropped_cc


def _sanitize_block_list(blocks: list[Any]) -> list[Any]:
    kept: list[Any] = []
    for block in blocks:
        sanitized_block, dropped_cc = _sanitize_block(block)
        kept.append(sanitized_block)
        if dropped_cc is not None:
            _promote_cache_control(kept, dropped_cc)
    return kept


def _tool_addition_definition(block: dict[str, Any]) -> dict[str, Any] | None:
    tool = block.get("tool")
    if not isinstance(tool, dict):
        return None
    definition = tool.get("definition")
    if isinstance(definition, dict) and isinstance(definition.get("name"), str):
        return definition
    return None


def _removed_tool_name(block: dict[str, Any]) -> str | None:
    for key in ("name", "tool_name"):
        value = block.get(key)
        if isinstance(value, str) and value:
            return value
    tool = block.get("tool")
    if isinstance(tool, dict):
        for key in ("name", "tool_name"):
            value = tool.get(key)
            if isinstance(value, str) and value:
                return value
        definition = tool.get("definition")
        if isinstance(definition, dict):
            value = definition.get("name")
            if isinstance(value, str) and value:
                return value
    return None


def _apply_tool_changes(
    tools: list[Any],
    additions: list[dict[str, Any]],
    removed_names: set[str],
) -> list[Any]:
    result: list[Any] = []
    index_by_name: dict[str, int] = {}
    for tool in tools:
        name = tool.get("name") if isinstance(tool, dict) else None
        if isinstance(name, str):
            if name in removed_names:
                continue
            index_by_name[name] = len(result)
        result.append(tool)
    for addition in additions:
        name = addition.get("name")
        if not isinstance(name, str) or name in removed_names:
            continue
        if name in index_by_name:
            result[index_by_name[name]] = addition
        else:
            index_by_name[name] = len(result)
            result.append(addition)
    return result
