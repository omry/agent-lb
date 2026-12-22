from __future__ import annotations

from app.core.anthropic.model_registry import get_anthropic_model_registry
from app.core.model_aliases import resolve_model
from app.core.openai.model_registry import get_model_registry
from app.core.providers import (
    ANTHROPIC_PROVIDER_NAME,
    GEMINI_PROVIDER_NAME,
    OPENAI_PROVIDER_NAME,
    normalize_provider_name,
)
from app.core.providers.gemini_models import get_gemini_model_registry
from app.db.models import Account


def filter_accounts_for_model(accounts: list[Account], model: str) -> list[Account]:
    openai_registry = get_model_registry()
    anthropic_registry = get_anthropic_model_registry()
    gemini_registry = get_gemini_model_registry()
    resolved_model = resolve_model(model)
    filtered: list[Account] = []
    for account in accounts:
        provider = normalize_provider_name(account.provider)
        if provider == OPENAI_PROVIDER_NAME:
            if not openai_registry.is_account_eligible_for_model(account.id, account.plan_type, model):
                continue
        elif provider == ANTHROPIC_PROVIDER_NAME:
            if not anthropic_registry.is_account_eligible_for_model(account.id, resolved_model):
                continue
        elif provider == GEMINI_PROVIDER_NAME:
            if not gemini_registry.is_account_eligible_for_model(account.id, resolved_model):
                continue
        filtered.append(account)
    return filtered
