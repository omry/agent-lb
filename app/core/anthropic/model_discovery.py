from __future__ import annotations

import asyncio
import logging
import time
import weakref
from dataclasses import dataclass
from datetime import datetime

from app.core.anthropic.model_registry import AnthropicModel, get_anthropic_model_registry
from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.providers import ANTHROPIC_PROVIDER_NAME, normalize_provider_name
from app.db.models import Account, AccountStatus
from app.db.session import get_background_session
from app.modules.accounts import probes
from app.modules.accounts.auth_manager import AuthManager
from app.modules.accounts.repository import AccountsRepository
from app.modules.proxy.account_cache import get_account_selection_cache
from app.modules.proxy.orm_clone import clone_account

logger = logging.getLogger(__name__)

_DISCOVERY_CONCURRENCY = 4
_FAILURE_COOLDOWN_SECONDS = 30.0
_LIMITED_LISTABLE_STATUSES = (AccountStatus.RATE_LIMITED, AccountStatus.QUOTA_EXCEEDED)

_refresh_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()
_inflight_tasks: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Task[AnthropicModelDiscoveryResult]
] = weakref.WeakKeyDictionary()
_background_tasks: set[asyncio.Task[AnthropicModelDiscoveryResult]] = set()
_last_failure: tuple[float, str] | None = None


@dataclass(frozen=True, slots=True)
class AnthropicModelDiscoveryResult:
    models: dict[str, AnthropicModel]
    fetched_at: datetime | None = None
    stale: bool = False
    error: str | None = None


def _refresh_lock() -> asyncio.Lock:
    return _refresh_locks.setdefault(asyncio.get_running_loop(), asyncio.Lock())


def reset_anthropic_model_discovery_state() -> None:
    global _last_failure
    _last_failure = None
    for task in list(_background_tasks):
        if not task.done():
            task.cancel()
    _background_tasks.clear()
    _inflight_tasks.clear()
    get_anthropic_model_registry().clear()


def _ttl_seconds() -> float:
    return float(get_settings().model_registry_refresh_interval_seconds)


def _finish_background_task(
    loop: asyncio.AbstractEventLoop,
    task: asyncio.Task[AnthropicModelDiscoveryResult],
) -> None:
    _background_tasks.discard(task)
    if _inflight_tasks.get(loop) is task:
        _inflight_tasks.pop(loop, None)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("Background Anthropic model discovery failed error=%s", type(exc).__name__)


async def _locked_refresh_anthropic_models(
    *,
    force: bool,
    repo: AccountsRepository | None,
) -> AnthropicModelDiscoveryResult:
    async with _refresh_lock():
        return await _refresh_anthropic_models(force=force, repo=repo)


def _start_or_get_refresh_task(*, force: bool) -> asyncio.Task[AnthropicModelDiscoveryResult]:
    loop = asyncio.get_running_loop()
    existing = _inflight_tasks.get(loop)
    if existing is not None and not existing.done():
        return existing
    task = asyncio.create_task(_locked_refresh_anthropic_models(force=force, repo=None))
    _inflight_tasks[loop] = task
    _background_tasks.add(task)
    task.add_done_callback(lambda finished: _finish_background_task(loop, finished))
    return task


async def ensure_anthropic_models_loaded(
    *,
    force: bool = False,
    repo: AccountsRepository | None = None,
    timeout_seconds: float | None = None,
) -> AnthropicModelDiscoveryResult:
    registry = get_anthropic_model_registry()
    ttl = _ttl_seconds()
    now = time.monotonic()

    if not force and registry.is_fresh(ttl_seconds=ttl, now=now):
        snapshot = registry.get_snapshot()
        assert snapshot is not None
        return AnthropicModelDiscoveryResult(models=snapshot.models, fetched_at=snapshot.fetched_at_utc)

    if not force and _last_failure is not None and (now - _last_failure[0]) < _FAILURE_COOLDOWN_SECONDS:
        snapshot = registry.get_snapshot()
        if snapshot is not None:
            return AnthropicModelDiscoveryResult(
                models=snapshot.models,
                fetched_at=snapshot.fetched_at_utc,
                stale=True,
                error=_last_failure[1],
            )
        return AnthropicModelDiscoveryResult(models={}, error=_last_failure[1])

    if timeout_seconds is None or repo is not None:
        return await _locked_refresh_anthropic_models(force=force, repo=repo)

    if not force:
        snapshot = registry.get_snapshot()
        if snapshot is not None:
            _start_or_get_refresh_task(force=False)
            return AnthropicModelDiscoveryResult(
                models=snapshot.models,
                fetched_at=snapshot.fetched_at_utc,
                stale=True,
            )

    task = _start_or_get_refresh_task(force=force)
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=timeout_seconds)
    except TimeoutError:
        snapshot = registry.get_snapshot()
        if snapshot is not None:
            return AnthropicModelDiscoveryResult(
                models=snapshot.models,
                fetched_at=snapshot.fetched_at_utc,
                stale=True,
            )
        return AnthropicModelDiscoveryResult(models={}, stale=True)


async def _load_anthropic_accounts(repo: AccountsRepository | None) -> tuple[list[Account], list[Account]]:
    active: list[Account] = []
    limited: list[Account] = []
    if repo is not None:
        accounts = [clone_account(account) for account in await repo.list_accounts()]
        await repo.release()
    else:
        async with get_background_session() as session:
            accounts = [clone_account(account) for account in await AccountsRepository(session).list_accounts()]

    for account in accounts:
        if normalize_provider_name(account.provider) != ANTHROPIC_PROVIDER_NAME:
            continue
        if account.status == AccountStatus.ACTIVE:
            active.append(account)
        elif account.status in _LIMITED_LISTABLE_STATUSES:
            limited.append(account)
    return active, limited


async def _fetch_account_models(
    account: Account,
    *,
    encryptor: TokenEncryptor,
    base_url: str,
    semaphore: asyncio.Semaphore,
    allow_refresh: bool,
) -> tuple[list[AnthropicModel], str | None]:
    async with semaphore:
        fresh = account
        try:
            if allow_refresh:
                async with get_background_session() as session:
                    repo = AccountsRepository(session)
                    fresh = clone_account(await AuthManager(repo).ensure_fresh(account, force=False))
                if fresh.status != AccountStatus.ACTIVE:
                    return [], None
            access_token = encryptor.decrypt(fresh.access_token_encrypted)
        except Exception as exc:
            return [], f"account token unavailable ({type(exc).__name__})"

        status, models = await probes.fetch_anthropic_models(access_token=access_token, base_url=base_url)
        if models:
            return models, None

        if status == 401 and allow_refresh:
            try:
                async with get_background_session() as session:
                    repo = AccountsRepository(session)
                    fresh = clone_account(await AuthManager(repo).ensure_fresh(fresh, force=True))
                if fresh.status == AccountStatus.ACTIVE:
                    access_token = encryptor.decrypt(fresh.access_token_encrypted)
                    status, models = await probes.fetch_anthropic_models(access_token=access_token, base_url=base_url)
                    if models:
                        return models, None
            except Exception as exc:
                return [], f"account token refresh failed ({type(exc).__name__})"

        return [], f"upstream model list returned HTTP {status}"


async def _probe_group(
    accounts: list[Account],
    *,
    encryptor: TokenEncryptor,
    base_url: str,
    allow_refresh: bool,
) -> tuple[dict[str, AnthropicModel], dict[str, frozenset[str]], str | None]:
    if not accounts:
        return {}, {}, None
    semaphore = asyncio.Semaphore(_DISCOVERY_CONCURRENCY)
    results = await asyncio.gather(
        *(
            _fetch_account_models(
                account,
                encryptor=encryptor,
                base_url=base_url,
                semaphore=semaphore,
                allow_refresh=allow_refresh,
            )
            for account in accounts
        )
    )
    merged: dict[str, AnthropicModel] = {}
    account_models: dict[str, frozenset[str]] = {}
    last_error: str | None = None
    for account, (models, error) in zip(accounts, results, strict=True):
        if models:
            account_models[account.id] = frozenset(model.id.strip().lower() for model in models if model.id.strip())
            for model in models:
                if model.id not in merged:
                    merged[model.id] = model
        if error is not None:
            last_error = error
    return merged, account_models, last_error


async def _refresh_anthropic_models(
    *,
    force: bool,
    repo: AccountsRepository | None,
) -> AnthropicModelDiscoveryResult:
    global _last_failure
    registry = get_anthropic_model_registry()
    ttl = _ttl_seconds()
    now = time.monotonic()

    if not force and registry.is_fresh(ttl_seconds=ttl, now=now):
        snapshot = registry.get_snapshot()
        assert snapshot is not None
        return AnthropicModelDiscoveryResult(models=snapshot.models, fetched_at=snapshot.fetched_at_utc)

    if not force and _last_failure is not None and (now - _last_failure[0]) < _FAILURE_COOLDOWN_SECONDS:
        snapshot = registry.get_snapshot()
        if snapshot is not None:
            return AnthropicModelDiscoveryResult(
                models=snapshot.models,
                fetched_at=snapshot.fetched_at_utc,
                stale=True,
                error=_last_failure[1],
            )
        return AnthropicModelDiscoveryResult(models={}, error=_last_failure[1])

    active_accounts, limited_accounts = await _load_anthropic_accounts(repo)
    if not active_accounts and not limited_accounts:
        error = "no Anthropic account can list models"
        _last_failure = (time.monotonic(), error)
        snapshot = registry.get_snapshot()
        if snapshot is not None:
            return AnthropicModelDiscoveryResult(
                models=snapshot.models,
                fetched_at=snapshot.fetched_at_utc,
                stale=True,
                error=error,
            )
        return AnthropicModelDiscoveryResult(models={}, error=error)

    encryptor = TokenEncryptor()
    base_url = get_settings().anthropic_upstream_base_url
    merged, account_models, last_error = await _probe_group(
        active_accounts,
        encryptor=encryptor,
        base_url=base_url,
        allow_refresh=True,
    )
    if not merged and limited_accounts:
        merged, account_models, limited_error = await _probe_group(
            limited_accounts,
            encryptor=encryptor,
            base_url=base_url,
            allow_refresh=False,
        )
        last_error = limited_error or last_error

    if merged:
        _last_failure = None
        active_account_ids = {account.id for account in active_accounts} | {account.id for account in limited_accounts}
        snapshot = registry.update(
            merged,
            account_models=account_models,
            active_account_ids=active_account_ids,
        )
        get_account_selection_cache().invalidate()
        logger.info("Anthropic model registry refreshed total_models=%d", len(snapshot.models))
        return AnthropicModelDiscoveryResult(models=snapshot.models, fetched_at=snapshot.fetched_at_utc)

    error = last_error or "no Anthropic account can list models"
    _last_failure = (time.monotonic(), error)
    snapshot = registry.get_snapshot()
    if snapshot is not None:
        return AnthropicModelDiscoveryResult(
            models=snapshot.models,
            fetched_at=snapshot.fetched_at_utc,
            stale=True,
            error=error,
        )
    return AnthropicModelDiscoveryResult(models={}, error=error)
