from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypedDict

import aiohttp

from app.core.anthropic import model_registry, models, parsing
from app.core.anthropic import pricing as anthropic_pricing
from app.core.auth.exchange_phase import ExchangePhase, aiohttp_exchange_phase
from app.core.auth.refresh import RefreshError, TokenRefreshResult
from app.core.clients.http import lease_http_session
from app.core.config.settings import get_settings
from app.core.providers.api_key_refresh import echo_api_key_refresh
from app.core.providers.types import AccountMetadata, ProviderOAuthConfig

KIMI_PROVIDER_NAME = "kimi"
KIMI_DEFAULT_PLAN = "kimi-coding"
KIMI_ACCESS_TOKEN_REFRESH_INTERVAL_SECONDS = 30 * 60


class KimiTokenResponse(TypedDict, total=False):
    access_token: str
    refresh_token: str
    expires_in: int
    scope: str
    token_type: str


@dataclass(frozen=True, slots=True)
class KimiProvider:
    name: str = KIMI_PROVIDER_NAME
    requires_id_token: bool = False
    model_registry: object = model_registry
    pricing: object = anthropic_pricing
    sse_parser: object = parsing
    request_normalizer: object = models
    access_token_refresh_interval_seconds: int | None = KIMI_ACCESS_TOKEN_REFRESH_INTERVAL_SECONDS

    def oauth_config(self) -> ProviderOAuthConfig:
        raise NotImplementedError("Kimi accounts are imported with credentials, not interactive OAuth")

    async def refresh_access_token(
        self,
        refresh_token: str,
        *,
        session: aiohttp.ClientSession | None = None,
        on_exchange_start: Callable[[], None] | None = None,
    ) -> TokenRefreshResult:
        if refresh_token.startswith("sk-"):
            return echo_api_key_refresh(refresh_token, plan_type=KIMI_DEFAULT_PLAN)

        settings = get_settings()
        payload = {
            "client_id": settings.kimi_oauth_client_id,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        }
        timeout = aiohttp.ClientTimeout(total=30)
        exchange_started = False

        def start_exchange() -> None:
            nonlocal exchange_started
            exchange_started = True
            if on_exchange_start:
                on_exchange_start()

        try:
            async with lease_http_session(session) as client_session:
                start_exchange()
                async with client_session.post(
                    settings.kimi_oauth_token_url,
                    data=payload,
                    timeout=timeout,
                ) as response:
                    try:
                        data = await response.json(content_type=None)
                    except Exception as exc:
                        if response.status >= 400:
                            raise RefreshError(
                                f"http_{response.status}",
                                f"Kimi token refresh failed ({response.status})",
                                response.status in {400, 401, 403},
                                phase=ExchangePhase.ANSWERED,
                                status_code=response.status,
                            ) from exc
                        raise RefreshError("invalid_response", "Kimi token refresh response unreadable", False) from exc
                    if response.status >= 400:
                        raise RefreshError(
                            f"http_{response.status}",
                            f"Kimi token refresh failed ({response.status})",
                            response.status in {400, 401, 403},
                            phase=ExchangePhase.ANSWERED,
                            status_code=response.status,
                        )
        except RefreshError:
            raise
        except RuntimeError as exc:
            if not exchange_started:
                raise RefreshError(
                    "transport_error", "HTTP client unavailable", False, phase=ExchangePhase.PRE_SEND
                ) from exc
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as exc:
            message = str(exc) or exc.__class__.__name__
            raise RefreshError(
                "transport_error",
                f"Transport error during Kimi token refresh: {message}",
                False,
                transport_error=True,
                phase=aiohttp_exchange_phase(exc),
            ) from exc

        if not isinstance(data, dict):
            raise RefreshError("invalid_response", "Kimi token refresh response must be an object", False)
        token_data: KimiTokenResponse = data
        access_token = token_data.get("access_token")
        rotated_refresh_token = token_data.get("refresh_token")
        expires_in = token_data.get("expires_in")
        if not isinstance(access_token, str) or not access_token:
            raise RefreshError("invalid_response", "Kimi token refresh response missing access_token", False)
        if not isinstance(rotated_refresh_token, str) or not rotated_refresh_token:
            raise RefreshError("invalid_response", "Kimi token refresh response missing refresh_token", False)

        return TokenRefreshResult(
            access_token=access_token,
            refresh_token=rotated_refresh_token,
            id_token=None,
            account_id=None,
            plan_type=KIMI_DEFAULT_PLAN,
            email=None,
            expires_in=expires_in if isinstance(expires_in, int) and expires_in > 0 else None,
        )

    def account_metadata_from_id_token(self, id_token: str | None) -> AccountMetadata:
        del id_token
        return AccountMetadata(account_id=None, email=None, plan_type=KIMI_DEFAULT_PLAN)
