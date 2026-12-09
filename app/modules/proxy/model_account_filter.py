from __future__ import annotations

from app.core.openai.model_registry import get_model_registry
from app.core.providers import OPENAI_PROVIDER_NAME, normalize_provider_name
from app.db.models import Account


def filter_accounts_for_model(accounts: list[Account], model: str) -> list[Account]:
    registry = get_model_registry()
    return [
        account
        for account in accounts
        if normalize_provider_name(account.provider) != OPENAI_PROVIDER_NAME
        or registry.is_account_eligible_for_model(account.id, account.plan_type, model)
    ]
