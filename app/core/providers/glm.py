from __future__ import annotations

from dataclasses import dataclass

import aiohttp

from app.core.anthropic import model_registry, models, parsing
from app.core.anthropic import pricing as anthropic_pricing
from app.core.auth.refresh import TokenRefreshResult
from app.core.providers.api_key_refresh import echo_api_key_refresh
from app.core.providers.types import AccountMetadata, ProviderOAuthConfig

GLM_PROVIDER_NAME = "glm"
GLM_DEFAULT_PLAN = "glm-coding"


@dataclass(frozen=True, slots=True)
class GlmProvider:
    name: str = GLM_PROVIDER_NAME
    requires_id_token: bool = False
    model_registry: object = model_registry
    pricing: object = anthropic_pricing
    sse_parser: object = parsing
    request_normalizer: object = models
    access_token_refresh_interval_seconds: int | None = None

    def oauth_config(self) -> ProviderOAuthConfig:
        raise NotImplementedError("GLM accounts are imported with API keys, not OAuth")

    async def refresh_access_token(
        self,
        refresh_token: str,
        *,
        session: aiohttp.ClientSession | None = None,
    ) -> TokenRefreshResult:
        del session
        return echo_api_key_refresh(refresh_token, plan_type=GLM_DEFAULT_PLAN)

    def account_metadata_from_id_token(self, id_token: str | None) -> AccountMetadata:
        del id_token
        return AccountMetadata(account_id=None, email=None, plan_type=GLM_DEFAULT_PLAN)
