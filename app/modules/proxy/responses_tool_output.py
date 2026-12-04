from __future__ import annotations

import logging
from typing import Any

from app.core.openai.requests import ResponsesRequest
from app.modules.proxy.gemini_command_output import HISTORICAL_TOOL_OUTPUT_CAP, cap_text_leaves

logger = logging.getLogger(__name__)

_MODEL_ITEM_TYPES = frozenset({"function_call", "custom_tool_call", "apply_patch_call", "reasoning"})
_TOOL_OUTPUT_TYPES = frozenset({"function_call_output", "custom_tool_call_output", "apply_patch_call_output"})


def _is_model_item(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    return item.get("role") == "assistant" or item.get("type") in _MODEL_ITEM_TYPES


def cap_responses_tool_outputs(request: ResponsesRequest) -> int:
    items = request.input
    if not isinstance(items, list):
        return 0
    last_model_idx = max((idx for idx, item in enumerate(items) if _is_model_item(item)), default=-1)
    if last_model_idx <= 0:
        return 0
    saved = 0
    capped = 0
    for idx, item in enumerate(items):
        if idx >= last_model_idx:
            break
        if not isinstance(item, dict) or item.get("type") not in _TOOL_OUTPUT_TYPES or "output" not in item:
            continue
        item["output"], cut = cap_text_leaves(item["output"], *HISTORICAL_TOOL_OUTPUT_CAP)
        if cut:
            capped += 1
            saved += cut
    if capped:
        logger.info("responses_tool_output_capped results=%d saved_bytes=%d", capped, saved)
    return saved
