from __future__ import annotations

from app.core.auth.refresh import TokenRefreshResult


def echo_api_key_refresh(api_key: str, *, plan_type: str) -> TokenRefreshResult:
    return TokenRefreshResult(
        access_token=api_key,
        refresh_token=api_key,
        id_token=None,
        account_id=None,
        plan_type=plan_type,
        email=None,
    )
