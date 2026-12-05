from __future__ import annotations

import re

from app.core.types import JsonValue
from app.core.utils.json_guards import is_json_mapping

_CLAIM_CODE_PATTERN = re.compile(r"rac_[A-Za-z0-9_-]{16,}")
_CLAIM_CODE_MASK = "rac_***"
_TOOL_RESULT_TYPES = frozenset({"mcp_call", "mcp_tool_call_output"})


def _scrub(value: JsonValue) -> JsonValue:
    if isinstance(value, str):
        return _CLAIM_CODE_PATTERN.sub(_CLAIM_CODE_MASK, value)
    if isinstance(value, list):
        return [_scrub(item) for item in value]
    if isinstance(value, dict):
        return {key: _scrub(item) for key, item in value.items()}
    return value


def _is_tool_result(item_type: JsonValue) -> bool:
    return isinstance(item_type, str) and (item_type.endswith("_call_output") or item_type in _TOOL_RESULT_TYPES)


def mask_tool_result(item: JsonValue) -> JsonValue:
    if not is_json_mapping(item) or not _is_tool_result(item.get("type")):
        return item
    output = item.get("output")
    masked = _scrub(output)
    if masked == output:
        return item
    return {**item, "output": masked}
