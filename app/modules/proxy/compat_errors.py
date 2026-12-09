from __future__ import annotations

import re
from typing import Any

from app.core.anthropic.model_registry import get_anthropic_model_registry
from app.core.anthropic.oauth import ANTHROPIC_PROVIDER_NAME
from app.core.model_aliases import resolve_model
from app.core.providers.anthropic_compat import get_anthropic_compat_profile
from app.core.providers.kimi import KIMI_PROVIDER_NAME
from app.core.resilience.overload import is_local_overload_error_code
from app.modules.proxy.account_cache import get_account_selection_cache
from app.modules.proxy.anthropic_proxy_error import AnthropicProxyError

_KIMI_PLAN_REFUSAL_MARKERS = ("does not have access to", "plan supports only")
STOP_STATUS = {"permission_error": 403}
_POOL_EXHAUSTED_CODES = frozenset({"no_accounts", "no_accounts_available", "no_eligible_accounts"})
_ANTHROPIC_MODEL_INELIGIBLE_MARKER = re.compile(
    r"(?:"
    r"not\s+(?:enabled|available|supported|allowed|authorized|permitted|found|entitled|accessible)"
    r"|no\s+access|does\s+not\s+have\s+access|access\s+(?:denied|restricted|to)"
    r"|permission\s+denied|unsupported|ineligible|does\s+not\s+exist|cannot\s+(?:access|use)"
    r"|unknown\s+model|invalid\s+model"
    r")",
    re.IGNORECASE,
)


def refresh_due(provider_name: str, status: int, account_id: str, retried_account_ids: set[str]) -> bool:
    return (
        status == 401
        and account_id not in retried_account_ids
        and provider_name in {ANTHROPIC_PROVIDER_NAME, KIMI_PROVIDER_NAME}
    )


def rejects_key(provider_name: str, status: int, error_code: str) -> bool:
    if provider_name == ANTHROPIC_PROVIDER_NAME:
        return False
    if provider_name == KIMI_PROVIDER_NAME:
        return status == 401 and error_code == "upstream_401"
    return True


def refuses_plan(provider_name: str, status: int, message: str) -> bool:
    lowered = message.casefold()
    return (
        provider_name == KIMI_PROVIDER_NAME
        and status == 403
        and any(marker in lowered for marker in _KIMI_PLAN_REFUSAL_MARKERS)
    )


def is_account_neutral_error_code(code: str | None) -> bool:
    return is_local_overload_error_code(code) or code in {
        "proxy_unavailable",
        "bridge_first_event_timeout",
    }


def pool_exhausted(exc: AnthropicProxyError, provider_name: str) -> bool:
    no_accounts_code = get_anthropic_compat_profile(provider_name).no_available_accounts_code
    return exc.code in _POOL_EXHAUSTED_CODES or exc.code == no_accounts_code


def _is_anthropic_model_ineligible(
    status: int,
    model: str,
    resolved_model: str,
    message: str,
    details: dict[str, Any] | None,
) -> bool:
    if status == 404 and isinstance(details, dict) and details.get("error_code") == "thread_not_found":
        return False
    lowered = message.strip().lower()
    if status == 404 and lowered.startswith("model:"):
        return True
    tokens = [token for token in (model.strip().lower(), resolved_model.strip().lower()) if token]
    if "model" not in lowered and not any(token in lowered for token in tokens):
        return False
    return bool(_ANTHROPIC_MODEL_INELIGIBLE_MARKER.search(message))


def model_ineligible_error(
    provider_name: str,
    status: int,
    account_id: str,
    model: str,
    message: str,
    code: str,
    details: dict[str, Any] | None = None,
) -> AnthropicProxyError | None:
    if provider_name != ANTHROPIC_PROVIDER_NAME or status not in {403, 404}:
        return None
    resolved_model = resolve_model(model)
    if not _is_anthropic_model_ineligible(status, model, resolved_model, message, details):
        return None
    get_anthropic_model_registry().evict_account_model(account_id, resolved_model)
    get_account_selection_cache().invalidate()
    return AnthropicProxyError(status, message, code=code, details=details)
