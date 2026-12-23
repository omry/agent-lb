from __future__ import annotations

import asyncio
import contextlib
import importlib
import logging
from dataclasses import dataclass, field
from typing import Protocol, cast

from app.core.anthropic.model_discovery import ensure_anthropic_models_loaded
from app.core.auth.refresh import RefreshError
from app.core.clients.http import refresh_http_client
from app.core.clients.model_fetcher import ModelFetchError, fetch_models_for_plan
from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.openai.model_registry import UpstreamModel, get_model_registry
from app.core.providers import OPENAI_PROVIDER_NAME, normalize_provider_name
from app.core.providers.gemini_discovery import ensure_gemini_models_loaded
from app.core.upstream_proxy import ResolvedUpstreamRoute, resolve_upstream_route
from app.db.models import Account, AccountStatus
from app.db.session import get_background_session
from app.modules.accounts.auth_manager import AccountNotOwnedError, AuthManager, access_token_hard_expired
from app.modules.accounts.repository import AccountsRepository
from app.modules.proxy.account_cache import get_account_selection_cache
from app.modules.proxy.orm_clone import clone_account

logger = logging.getLogger(__name__)

_DISCOVERY_CONCURRENCY = 4


class _LeaderElectionLike(Protocol):
    async def try_acquire(self) -> bool: ...


@dataclass(slots=True)
class _TransportRecoveryState:
    attempted: bool = False


def _get_leader_election() -> _LeaderElectionLike:
    module = importlib.import_module("app.core.scheduling.leader_election")
    return cast(_LeaderElectionLike, module.get_leader_election())


@dataclass(slots=True)
class ModelRefreshScheduler:
    interval_seconds: int
    enabled: bool
    _task: asyncio.Task[None] | None = None
    _stop: asyncio.Event = field(default_factory=asyncio.Event)

    async def start(self) -> None:
        if not self.enabled:
            return
        if self._task and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        if not self._task:
            return
        self._stop.set()
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    async def _run_loop(self) -> None:
        while not self._stop.is_set():
            await self._refresh_once()
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval_seconds)
            except asyncio.TimeoutError:
                continue

    async def _refresh_once(self) -> None:
        is_leader = await _get_leader_election().try_acquire()
        await self._refresh_openai_models(refresh_credentials=is_leader)
        if not is_leader:
            return
        await self._refresh_anthropic_models()
        await self._refresh_gemini_models()

    async def _refresh_openai_models(self, *, refresh_credentials: bool) -> None:
        try:
            async with get_background_session() as session:
                accounts = [clone_account(account) for account in await AccountsRepository(session).list_accounts()]

            candidates = _active_openai_accounts(accounts)
            if not candidates:
                logger.debug("No active OpenAI accounts for model registry refresh")
                return

            encryptor = TokenEncryptor()
            semaphore = asyncio.Semaphore(_DISCOVERY_CONCURRENCY)
            fetched = await asyncio.gather(
                *(
                    _fetch_for_account(account, encryptor, semaphore=semaphore, refresh_credentials=refresh_credentials)
                    for account in candidates
                )
            )

            per_account_results: dict[str, list[UpstreamModel]] = {}
            account_plan_types: dict[str, str] = {}
            active_account_ids: set[str] = set()
            for account, models in zip(candidates, fetched, strict=True):
                active_account_ids.add(account.id)
                if account.plan_type:
                    account_plan_types[account.id] = account.plan_type
                if models is not None:
                    per_account_results[account.id] = models

            if per_account_results:
                registry = get_model_registry()
                await registry.update_accounts(
                    per_account_results,
                    account_plan_types=account_plan_types,
                    active_account_ids=active_account_ids,
                )
                snapshot = registry.get_snapshot()
                total_models = len(snapshot.models) if snapshot else 0
                total_plans = len(snapshot.plan_models) if snapshot else 0
                logger.info(
                    "Model registry refreshed accounts=%d/%d plans=%d total_models=%d",
                    len(per_account_results),
                    len(candidates),
                    total_plans,
                    total_models,
                )
                get_account_selection_cache().invalidate()
            else:
                logger.warning("Model registry refresh failed for all OpenAI accounts")
        except Exception:
            logger.exception("OpenAI model registry refresh failed")

    async def _refresh_anthropic_models(self) -> None:
        try:
            await ensure_anthropic_models_loaded(force=True)
        except Exception:
            logger.exception("Anthropic model registry refresh failed")

    async def _refresh_gemini_models(self) -> None:
        try:
            await ensure_gemini_models_loaded(force=True)
        except Exception:
            logger.exception("Gemini model registry refresh failed")


def _active_openai_accounts(accounts: list[Account]) -> list[Account]:
    return [
        account
        for account in accounts
        if normalize_provider_name(account.provider) == OPENAI_PROVIDER_NAME
        and account.status == AccountStatus.ACTIVE
    ]


def _error_summary(exc: BaseException) -> str:
    if isinstance(exc, ModelFetchError):
        summary = f"status={exc.status_code} transport={exc.transport_error}"
        if exc.message:
            summary = f"{summary} message={_compact_error_message(exc.message)}"
        return summary
    if isinstance(exc, RefreshError):
        summary = f"code={exc.code} permanent={exc.is_permanent} transport={exc.transport_error}"
        if exc.message:
            summary = f"{summary} message={_compact_error_message(exc.message)}"
        return summary

    message = _compact_error_message(str(exc))
    if message:
        return f"{exc.__class__.__name__}: {message}"
    return exc.__class__.__name__


def _compact_error_message(message: str) -> str:
    return " ".join(message.split())


async def _fetch_for_account(
    account: Account,
    encryptor: TokenEncryptor,
    *,
    semaphore: asyncio.Semaphore,
    refresh_credentials: bool,
) -> list[UpstreamModel] | None:
    transport_recovery = _TransportRecoveryState()

    async with semaphore:
        try:
            if not refresh_credentials:
                if access_token_hard_expired(encryptor, account):
                    return None
                return await _fetch_models_with_transport_recovery(
                    account, encryptor, transport_recovery=transport_recovery
                )
            async with get_background_session() as session:
                auth_manager = AuthManager(AccountsRepository(session))
                fresh = clone_account(
                    await _ensure_fresh_with_transport_recovery(
                        auth_manager,
                        account,
                        transport_recovery=transport_recovery,
                    )
                )
            return await _fetch_models_with_transport_recovery(
                fresh,
                encryptor,
                transport_recovery=transport_recovery,
            )
        except ModelFetchError as exc:
            if refresh_credentials and exc.status_code == 401:
                try:
                    async with get_background_session() as session:
                        auth_manager = AuthManager(AccountsRepository(session))
                        fresh = clone_account(
                            await _ensure_fresh_with_transport_recovery(
                                auth_manager,
                                account,
                                force=True,
                                transport_recovery=transport_recovery,
                            )
                        )
                    return await _fetch_models_with_transport_recovery(
                        fresh,
                        encryptor,
                        transport_recovery=transport_recovery,
                    )
                except (ModelFetchError, RefreshError, AccountNotOwnedError) as retry_exc:
                    logger.warning(
                        "Model fetch auth retry failed account=%s plan=%s initial_error=%s retry_error=%s",
                        account.id,
                        account.plan_type,
                        _error_summary(exc),
                        _error_summary(retry_exc),
                    )
                    return None
            logger.warning(
                "Model fetch failed account=%s plan=%s error=%s",
                account.id,
                account.plan_type,
                _error_summary(exc),
            )
            return None
        except (RefreshError, AccountNotOwnedError) as exc:
            logger.warning(
                "Token refresh failed for model fetch account=%s plan=%s error=%s",
                account.id,
                account.plan_type,
                _error_summary(exc),
            )
            return None
        except Exception as exc:
            logger.warning(
                "Unexpected error during model fetch account=%s plan=%s error=%s",
                account.id,
                account.plan_type,
                _error_summary(exc),
                exc_info=True,
            )
            return None


async def _ensure_fresh_with_transport_recovery(
    auth_manager: AuthManager,
    account: Account,
    *,
    transport_recovery: _TransportRecoveryState,
    force: bool = False,
) -> Account:
    try:
        return await auth_manager.ensure_fresh(account, force=force)
    except RefreshError as exc:
        if not exc.transport_error or transport_recovery.attempted:
            raise

        await _refresh_http_client_after_transport_error(account, exc)
        transport_recovery.attempted = True
        return await auth_manager.ensure_fresh(account, force=force)


async def _fetch_models_with_transport_recovery(
    account: Account,
    encryptor: TokenEncryptor,
    *,
    transport_recovery: _TransportRecoveryState,
) -> list[UpstreamModel]:
    access_token = encryptor.decrypt(account.access_token_encrypted)
    account_id = account.chatgpt_account_id
    route = await _resolve_upstream_route_for_account(account, operation="model_discovery")

    try:
        return await fetch_models_for_plan(
            access_token,
            account_id,
            route=route,
            allow_direct_egress=route is None,
        )
    except ModelFetchError as exc:
        if not exc.transport_error or transport_recovery.attempted:
            raise

        await _refresh_http_client_after_transport_error(account, exc)
        transport_recovery.attempted = True
        access_token = encryptor.decrypt(account.access_token_encrypted)
        account_id = account.chatgpt_account_id
        route = await _resolve_upstream_route_for_account(account, operation="model_discovery")
        return await fetch_models_for_plan(
            access_token,
            account_id,
            route=route,
            allow_direct_egress=route is None,
        )


async def _resolve_upstream_route_for_account(account: Account, *, operation: str) -> ResolvedUpstreamRoute | None:
    async with get_background_session() as session:
        return await resolve_upstream_route(
            session,
            account_id=account.id,
            operation=operation,
            scope="account",
        )


async def _refresh_http_client_after_transport_error(account: Account, transport_exc: BaseException) -> None:
    try:
        await refresh_http_client()
    except Exception as refresh_exc:
        logger.warning(
            "Model fetch transport recovery failed account=%s plan=%s transport_error=%s refresh_error=%s",
            account.id,
            account.plan_type,
            _error_summary(transport_exc),
            _error_summary(refresh_exc),
        )
        raise
    logger.info(
        "Refreshed shared HTTP client after model fetch transport error; retrying account=%s plan=%s error=%s",
        account.id,
        account.plan_type,
        _error_summary(transport_exc),
    )


def build_model_refresh_scheduler() -> ModelRefreshScheduler:
    settings = get_settings()
    return ModelRefreshScheduler(
        interval_seconds=settings.model_registry_refresh_interval_seconds,
        enabled=settings.model_registry_enabled,
    )
