from __future__ import annotations

import asyncio
import logging
import time
import weakref

from app.core.auth.refresh import RefreshError
from app.core.clients.code_assist import CodeAssistError
from app.core.clients.gemini_usage import fetch_gemini_models
from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.providers import GEMINI_PROVIDER_NAME, normalize_provider_name
from app.core.providers.gemini_models import GeminiModel, get_gemini_model_registry
from app.db.models import Account, AccountStatus
from app.db.session import get_background_session
from app.modules.accounts.auth_manager import AccountNotOwnedError, AuthManager
from app.modules.accounts.repository import AccountsRepository
from app.modules.proxy.account_cache import get_account_selection_cache
from app.modules.proxy.orm_clone import clone_account

logger = logging.getLogger(__name__)

_DISCOVERY_CONCURRENCY = 4
_FAILURE_COOLDOWN_SECONDS = 30.0
_LIMITED_LISTABLE_STATUSES = (AccountStatus.RATE_LIMITED, AccountStatus.QUOTA_EXCEEDED)

_refresh_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()
_inflight_tasks: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Task[tuple[GeminiModel, ...]]
] = weakref.WeakKeyDictionary()
_background_tasks: set[asyncio.Task[tuple[GeminiModel, ...]]] = set()
_last_failure_at: float | None = None


def _refresh_lock() -> asyncio.Lock:
    return _refresh_locks.setdefault(asyncio.get_running_loop(), asyncio.Lock())


def reset_gemini_model_discovery_state() -> None:
    global _last_failure_at
    _last_failure_at = None
    for task in list(_background_tasks):
        if not task.done():
            task.cancel()
    _background_tasks.clear()
    _inflight_tasks.clear()
    get_gemini_model_registry().clear_discovered()


def _ttl_seconds() -> float:
    return float(get_settings().model_registry_refresh_interval_seconds)


def _finish_background_task(
    loop: asyncio.AbstractEventLoop,
    task: asyncio.Task[tuple[GeminiModel, ...]],
) -> None:
    _background_tasks.discard(task)
    if _inflight_tasks.get(loop) is task:
        _inflight_tasks.pop(loop, None)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("Background Gemini model discovery failed error=%s", type(exc).__name__)


async def _locked_refresh_gemini_models(*, force: bool) -> tuple[GeminiModel, ...]:
    async with _refresh_lock():
        return await _refresh_gemini_models(force=force)


def _start_or_get_refresh_task(*, force: bool) -> asyncio.Task[tuple[GeminiModel, ...]]:
    loop = asyncio.get_running_loop()
    existing = _inflight_tasks.get(loop)
    if existing is not None and not existing.done():
        return existing
    task = asyncio.create_task(_locked_refresh_gemini_models(force=force))
    _inflight_tasks[loop] = task
    _background_tasks.add(task)
    task.add_done_callback(lambda finished: _finish_background_task(loop, finished))
    return task


async def ensure_gemini_models_loaded(
    *,
    force: bool = False,
    timeout_seconds: float | None = None,
    allow_stale: bool = True,
) -> tuple[GeminiModel, ...]:
    registry = get_gemini_model_registry()
    ttl = _ttl_seconds()
    now = time.monotonic()

    if not force and registry.is_fresh(ttl_seconds=ttl, now=now):
        return registry.models

    if not force and _last_failure_at is not None and (now - _last_failure_at) < _FAILURE_COOLDOWN_SECONDS:
        return registry.models

    if timeout_seconds is None:
        return await _locked_refresh_gemini_models(force=force)

    if not force and allow_stale and registry.has_snapshot():
        _start_or_get_refresh_task(force=False)
        return registry.models

    task = _start_or_get_refresh_task(force=force)
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=timeout_seconds)
    except TimeoutError:
        return registry.models


async def _load_gemini_accounts() -> tuple[list[Account], list[Account]]:
    async with get_background_session() as session:
        accounts = [clone_account(account) for account in await AccountsRepository(session).list_accounts()]

    active: list[Account] = []
    limited: list[Account] = []
    for account in accounts:
        if normalize_provider_name(account.provider) != GEMINI_PROVIDER_NAME:
            continue
        if account.status == AccountStatus.ACTIVE:
            active.append(account)
        elif account.status in _LIMITED_LISTABLE_STATUSES:
            limited.append(account)
    return active, limited


async def _fetch_account_gemini_models(
    account: Account,
    *,
    encryptor: TokenEncryptor,
    semaphore: asyncio.Semaphore,
    allow_refresh: bool,
) -> tuple[bool, list[GeminiModel]]:
    async with semaphore:
        fresh = account
        try:
            if allow_refresh:
                async with get_background_session() as session:
                    fresh = clone_account(await AuthManager(AccountsRepository(session)).ensure_fresh(account, force=False))
                if fresh.status != AccountStatus.ACTIVE:
                    return False, []
            access_token = encryptor.decrypt(fresh.access_token_encrypted)
        except (RefreshError, AccountNotOwnedError) as exc:
            logger.debug("Gemini model discovery skipped account=%s error=%s", account.id, type(exc).__name__)
            return False, []
        except Exception as exc:
            logger.debug("Gemini model discovery token unavailable account=%s error=%s", account.id, type(exc).__name__)
            return False, []

        try:
            return True, await fetch_gemini_models(access_token=access_token, project_id=fresh.workspace_id)
        except CodeAssistError as exc:
            if exc.status_code == 401 and allow_refresh:
                try:
                    async with get_background_session() as session:
                        fresh = clone_account(
                            await AuthManager(AccountsRepository(session)).ensure_fresh(fresh, force=True)
                        )
                    if fresh.status == AccountStatus.ACTIVE:
                        access_token = encryptor.decrypt(fresh.access_token_encrypted)
                        return True, await fetch_gemini_models(access_token=access_token, project_id=fresh.workspace_id)
                except Exception as retry_exc:
                    logger.warning(
                        "Gemini model discovery auth retry failed account=%s error=%s",
                        account.id,
                        type(retry_exc).__name__,
                    )
                    return False, []
            logger.warning(
                "Gemini model discovery failed account=%s status=%s",
                account.id,
                exc.status_code,
            )
            return False, []
        except Exception as exc:
            logger.warning(
                "Unexpected error during Gemini model discovery account=%s error=%s",
                account.id,
                type(exc).__name__,
            )
            return False, []


async def _probe_group(
    accounts: list[Account],
    *,
    encryptor: TokenEncryptor,
    allow_refresh: bool,
) -> tuple[bool, list[GeminiModel], dict[str, frozenset[str]]]:
    if not accounts:
        return False, [], {}
    semaphore = asyncio.Semaphore(_DISCOVERY_CONCURRENCY)
    results = await asyncio.gather(
        *(
            _fetch_account_gemini_models(
                account,
                encryptor=encryptor,
                semaphore=semaphore,
                allow_refresh=allow_refresh,
            )
            for account in accounts
        )
    )
    succeeded = False
    merged: list[GeminiModel] = []
    seen: set[str] = set()
    account_models: dict[str, frozenset[str]] = {}
    for account, (ok, models) in zip(accounts, results, strict=True):
        if ok:
            succeeded = True
            account_models[account.id] = frozenset(model.canonical_model for model in models)
        for model in models:
            if model.model_id not in seen:
                seen.add(model.model_id)
                merged.append(model)
    return succeeded, merged, account_models


async def _refresh_gemini_models(*, force: bool) -> tuple[GeminiModel, ...]:
    global _last_failure_at
    registry = get_gemini_model_registry()
    ttl = _ttl_seconds()
    now = time.monotonic()

    if not force and registry.is_fresh(ttl_seconds=ttl, now=now):
        return registry.models

    if not force and _last_failure_at is not None and (now - _last_failure_at) < _FAILURE_COOLDOWN_SECONDS:
        return registry.models

    active_accounts, limited_accounts = await _load_gemini_accounts()
    if not active_accounts and not limited_accounts:
        _last_failure_at = time.monotonic()
        return registry.models

    encryptor = TokenEncryptor()
    succeeded, merged, account_models = await _probe_group(active_accounts, encryptor=encryptor, allow_refresh=True)
    if not succeeded and limited_accounts:
        succeeded, merged, account_models = await _probe_group(
            limited_accounts, encryptor=encryptor, allow_refresh=False
        )

    if succeeded:
        _last_failure_at = None
        active_account_ids = {account.id for account in active_accounts} | {account.id for account in limited_accounts}
        models = registry.update(
            merged,
            account_models=account_models,
            active_account_ids=active_account_ids,
        )
        get_account_selection_cache().invalidate()
        logger.info("Gemini model registry refreshed total_models=%d", len(models))
        return models

    _last_failure_at = time.monotonic()
    return registry.models
