from __future__ import annotations

import re

CANONICAL_TASK_CLASSES = frozenset(
    {
        "visual_docs_ui",
        "architecture_planning",
        "architecture_product_strategy",
        "hard_code_debug",
        "review_eval_judge",
        "daily_coord_exec",
        "tight_spec_worker",
        "lightweight_meta",
        "e2e_browser_cua",
        "quota_fallback",
    }
)

TASK_CLASS_ALIASES: dict[str, str] = {
    "implementation": "daily_coord_exec",
    "general": "daily_coord_exec",
    "research": "daily_coord_exec",
    "review_judge": "review_eval_judge",
    "visual_ui": "visual_docs_ui",
    "visual": "visual_docs_ui",
    "review": "review_eval_judge",
    "architecture": "architecture_planning",
    "hard_code": "hard_code_debug",
    "daily": "daily_coord_exec",
    "tight_spec": "tight_spec_worker",
    "lightweight": "lightweight_meta",
    "e2e": "e2e_browser_cua",
    "quota": "quota_fallback",
}

_TASK_CLASS_RE = re.compile(r"[a-z0-9][a-z0-9_.:/-]{0,63}\Z")


def normalize_task_class(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().lower()
    if not cleaned:
        return None
    mapped = TASK_CLASS_ALIASES.get(cleaned) or TASK_CLASS_ALIASES.get(cleaned.replace("-", "_"))
    candidate = mapped or cleaned[:64]
    return candidate if _TASK_CLASS_RE.fullmatch(candidate) else None
