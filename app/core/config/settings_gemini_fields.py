from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode

_DEFAULT_GEMINI_BACKGROUND_INTENTS = (
    "background",
    "routine",
    "cron",
    "passive",
    "low",
    "batch",
    "sweep",
)


class GeminiSettingsFields(BaseSettings):
    gemini_oauth_authorize_url: str = "https://accounts.google.com/o/oauth2/v2/auth"
    gemini_oauth_token_url: str = "https://oauth2.googleapis.com/token"
    gemini_oauth_redirect_uri: str = "https://antigravity.google/oauth-callback"
    gemini_oauth_scope: str = (
        "openid https://www.googleapis.com/auth/userinfo.email https://www.googleapis.com/auth/userinfo.profile "
        "https://www.googleapis.com/auth/cloud-platform https://www.googleapis.com/auth/cclog "
        "https://www.googleapis.com/auth/experimentsandconfigs https://www.googleapis.com/auth/aicode"
    )
    gemini_oauth_client_id_secret_name: str = "agent-lb-gemini-oauth-client-id"
    gemini_oauth_client_secret_name: str = "agent-lb-gemini-oauth-client-secret"
    gemini_oauth_client_id: str | None = None
    gemini_oauth_client_secret: SecretStr | None = None
    gemini_code_assist_base_url: str = "https://daily-cloudcode-pa.googleapis.com"
    gemini_code_assist_model: str = "gemini-4-neon"
    gemini_oauth_userinfo_url: str = "https://openidconnect.googleapis.com/v1/userinfo"
    gemini_upstream: Literal["code_assist", "fake"] = "code_assist"
    gemini_routing_strategy: Literal["capacity_weighted", "usage_weighted", "round_robin"] = "capacity_weighted"
    gemini_prefer_earlier_reset_accounts: bool = False
    gemini_background_weekly_floor_share: float = Field(default=0.05, ge=0.0, le=1.0)
    gemini_background_breaker_action: Literal["downgrade", "shed"] = "downgrade"
    gemini_background_downgrade_model: str = "gemini-3.5-flash-lite"
    gemini_background_intents: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: list(_DEFAULT_GEMINI_BACKGROUND_INTENTS)
    )
    gemini_retroactive_tool_output_cap_enabled: bool = False
    gemini_subagent_default_effort: str = "medium"
    gemini_runaway_guard_enabled: bool = True
    gemini_runaway_max_requests: int = Field(default=300, ge=1)
    gemini_runaway_max_usd: float = Field(default=35.0, gt=0)
    gemini_runaway_max_consecutive_errors: int = Field(default=12, ge=1)
    gemini_runaway_idle_reset_seconds: float = Field(default=180.0, gt=0)
    gemini_runaway_cooldown_seconds: float = Field(default=180.0, gt=0)

    @field_validator("gemini_background_intents", mode="before")
    @classmethod
    def _normalize_gemini_background_intents(cls, value: str | list[str] | None) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            return [entry.strip().lower() for entry in value.split(",") if entry.strip()]
        if isinstance(value, list):
            return [entry.strip().lower() for entry in value if isinstance(entry, str) and entry.strip()]
        raise TypeError("gemini_background_intents must be a list or comma-separated string")
