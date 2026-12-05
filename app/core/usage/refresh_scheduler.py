from __future__ import annotations

import asyncio
import contextlib
import importlib
import logging
from dataclasses import dataclass, field
from datetime import timezone
from typing import IO, AsyncIterator, Protocol, cast

from app.core.audit.service import AuditDetails, AuditService
from app.core.auth.refresh import RefreshError
from app.core.balancer import TOKENS_LOST_REASON
from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.providers import ANTHROPIC_PROVIDER_NAME, KIMI_PROVIDER_NAME, OPENAI_PROVIDER_NAME
from app.core.usage import capacity_for_plan
from app.core.usage.refresh_lock import try_usage_refresh_process_lock
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, UsageHistory
from app.db.session import get_background_session
from app.modules.accounts.auth_exchange import exchange_timeout_seconds, refresh_token_material_fingerprint
from app.modules.accounts.auth_manager import (
    AuthManager,
    is_locally_owned,
)
from app.modules.accounts.repository import AccountsRepository
from app.modules.accounts.subscription_status import is_subscription_usable
from app.modules.limit_warmup.repository import LimitWarmupRepository
from app.modules.limit_warmup.service import LimitWarmupService, StreamingLimitWarmupSender
from app.modules.proxy.account_cache import get_account_selection_cache
from app.modules.proxy.load_balancer import background_recovery_state_from_account
from app.modules.proxy.rate_limit_cache import get_rate_limit_headers_cache
from app.modules.quota_planner.repository import QuotaPlannerRepository
from app.modules.request_logs.repository import RequestLogsRepository
from app.modules.settings.repository import SettingsRepository
from app.modules.usage.refresh_rules import (
    USAGE_REFRESH_PROVIDERS,
    USAGE_REFRESH_SINGLEFLIGHT,
    anthropic_reset_refresh_due,
)
from app.modules.usage.repository import AdditionalUsageRepository, UsageRepository
from app.modules.usage.updater import UsageUpdater

logger = logging.getLogger(__name__)

_RECOVERABLE_ACCOUNT_STATUSES = frozenset({AccountStatus.RATE_LIMITED, AccountStatus.QUOTA_EXCEEDED})


class _LeaderElectionLike(Protocol):
    async def try_acquire(self) -> bool: ...


class _RecoverableAccountsRepository(Protocol):
    async def update_status_if_current(
        self,
        account_id: str,
        status: AccountStatus,
        deactivation_reason: str | None = None,
        reset_at: int | None = None,
        blocked_at: int | None | object = None,
        *,
        expected_status: AccountStatus,
        expected_deactivation_reason: str | None = None,
        expected_reset_at: int | None = None,
        expected_blocked_at: int | None | object = None,
    ) -> bool: ...


class _LatestUsageRepository(Protocol):
    async def latest_by_account(self, window: str | None = None) -> dict[str, UsageHistory]: ...


def _get_leader_election() -> _LeaderElectionLike:
    module = importlib.import_module("app.core.scheduling.leader_election")
    return cast(_LeaderElectionLike, module.get_leader_election())


@dataclass(slots=True)
class UsageRefreshScheduler:
    interval_seconds: int
    enabled: bool
    _task: asyncio.Task[None] | None = None
    _stop: asyncio.Event = field(default_factory=asyncio.Event)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _process_lock: IO[str] | None = field(default=None, repr=False)

    async def start(self) -> None:
        if not self.enabled:
            return
        if self._task and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        if self._process_lock is not None:
            self._process_lock.close()
            self._process_lock = None
        await USAGE_REFRESH_SINGLEFLIGHT.cancel_all()

    async def _run_loop(self) -> None:
        announced_wait = False
        while not self._stop.is_set():
            if self._process_lock is None:
                self._process_lock = try_usage_refresh_process_lock()
            if self._process_lock is None:
                if not announced_wait:
                    logger.info("Usage refresh waiting; another process holds the poller lock")
                    announced_wait = True
            else:
                announced_wait = False
                await self._refresh_once()
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval_seconds)
            except asyncio.TimeoutError:
                continue

    async def _refresh_once(self) -> None:
        if not await _get_leader_election().try_acquire():
            return
        async with self._lock:
            audit_events: list[tuple[str, AuditDetails]] = []
            try:
                async with get_background_session() as session:
                    usage_repo = UsageRepository(session)
                    accounts_repo = AccountsRepository(session)
                    additional_usage_repo = AdditionalUsageRepository(session)
                    settings_repo = SettingsRepository(session)
                    warmup_repo = LimitWarmupRepository(session)
                    request_logs_repo = RequestLogsRepository(session)
                    before_primary = await usage_repo.latest_by_account(window="primary")
                    before_secondary = await usage_repo.latest_by_account(window="secondary")
                    all_accounts = await accounts_repo.list_accounts()
                    accounts = _usage_refresh_accounts(all_accounts)
                    uncertain_accounts = [
                        Account(**{column.key: getattr(account, column.key) for column in Account.__table__.columns})
                        for account in all_accounts
                        if account.provider in {ANTHROPIC_PROVIDER_NAME, OPENAI_PROVIDER_NAME, KIMI_PROVIDER_NAME}
                        and account.status == AccountStatus.EXCHANGE_UNCERTAIN
                        and is_locally_owned(account, get_settings())
                    ]
                    if uncertain_accounts:
                        auth_manager = AuthManager(accounts_repo)
                        settings = get_settings()
                        encryptor = TokenEncryptor()
                        for account in uncertain_accounts:
                            try:
                                if account.provider in settings.exchange_auto_reset_providers:
                                    result = await accounts_repo.auto_reset_exchange_intent(
                                        account.id,
                                        refresh_token_material_fingerprint(encryptor, account.refresh_token_encrypted),
                                        timeout_seconds=exchange_timeout_seconds(),
                                        base_seconds=settings.exchange_auto_reset_base_seconds,
                                        max_attempts=settings.exchange_auto_reset_max_attempts,
                                    )
                                    details = {
                                        "account_id": account.id,
                                        "attempt": result.attempt,
                                        "prior_replay": result.prior_replay,
                                        "prior_reason": result.prior_reason,
                                    }
                                    if result.outcome == "reset":
                                        logger.info(
                                            "Uncertain exchange auto-reset account_id=%s attempt=%d "
                                            "prior_replay=%s prior_reason=%s",
                                            account.id,
                                            result.attempt,
                                            result.prior_replay,
                                            result.prior_reason,
                                        )
                                        audit_events.append(("account_exchange_auto_reset", details))
                                    elif result.outcome == "exhausted":
                                        logger.warning(
                                            "Uncertain exchange auto-recovery exhausted account_id=%s; "
                                            "exchange-reset or re-login needed",
                                            account.id,
                                        )
                                        audit_events.append(("account_exchange_auto_exhausted", details))
                                    elif result.outcome == "unsaved":
                                        await accounts_repo.update_status(
                                            account.id,
                                            AccountStatus.REAUTH_REQUIRED,
                                            TOKENS_LOST_REASON,
                                            expected_refresh_token_encrypted=account.refresh_token_encrypted,
                                        )
                                        logger.warning(
                                            "Uncertain exchange tokens lost before saving account_id=%s provider=%s; "
                                            "consumed refresh token not replayed, re-login required",
                                            account.id,
                                            account.provider,
                                        )
                                        audit_events.append(("account_exchange_unsaved_lost", details))
                                        get_account_selection_cache().invalidate()
                                        continue
                                await auth_manager.ensure_fresh(account, recover_uncertain=True)
                            except RefreshError as exc:
                                logger.debug(
                                    "Uncertain exchange recovery deferred account_id=%s code=%s", account.id, exc.code
                                )
                            except Exception:
                                logger.warning(
                                    "Uncertain exchange recovery failed account_id=%s", account.id, exc_info=True
                                )

                        accounts = _usage_refresh_accounts(await accounts_repo.list_accounts(refresh_existing=True))
                    updater = UsageUpdater(usage_repo, accounts_repo, additional_usage_repo)
                    now_epoch = utcnow().replace(tzinfo=timezone.utc).timestamp()
                    near_anthropic_reset = any(
                        account.provider == ANTHROPIC_PROVIDER_NAME
                        and is_subscription_usable(account)
                        and account.limit_warmup_enabled
                        and account.status in {AccountStatus.ACTIVE, AccountStatus.RATE_LIMITED}
                        and (entry := before_primary.get(account.id)) is not None
                        and entry.reset_at is not None
                        and now_epoch - 60 <= entry.reset_at <= now_epoch + 180
                        for account in accounts
                    )
                    for account in accounts:
                        if anthropic_reset_refresh_due(
                            account,
                            before_primary.get(account.id),
                            before_secondary.get(account.id),
                            now_epoch,
                        ):
                            await updater.force_refresh(account)

                    ordinary_usage_written = False
                    if not near_anthropic_reset:
                        ordinary_usage_written = await updater.refresh_accounts(
                            accounts, await usage_repo.latest_by_account(window="primary")
                        )
                    after_primary = await usage_repo.latest_by_account(window="primary")
                    after_secondary = await usage_repo.latest_by_account(window="secondary")
                    anthropic_standard = await additional_usage_repo.latest_by_account("anthropic_standard", "primary")
                    refreshed_accounts = _usage_refresh_accounts(
                        await accounts_repo.list_accounts(refresh_existing=True),
                    )
                    await reconcile_recoverable_account_statuses(
                        accounts_repo=accounts_repo,
                        usage_repo=usage_repo,
                        accounts=refreshed_accounts,
                    )
                    refreshed_accounts = _usage_refresh_accounts(
                        await accounts_repo.list_accounts(refresh_existing=True),
                    )
                    warmup_accounts = _warmup_eligible_accounts(refreshed_accounts)
                    if not ordinary_usage_written:
                        warmup_accounts = [
                            account for account in warmup_accounts if account.provider == ANTHROPIC_PROVIDER_NAME
                        ]
                    if warmup_accounts:
                        dashboard_settings = await settings_repo.get_or_create()
                        planner_settings = await QuotaPlannerRepository(session).get_settings()
                        accounts_by_id = {account.id: account for account in refreshed_accounts}

                        async def confirm_anthropic_prime(account_id: str, sent_at: int) -> bool:
                            account = accounts_by_id[account_id]
                            for _ in range(3):
                                await updater.force_refresh(account)
                                observed = await usage_repo.latest_entry_for_account(account_id, window="primary")
                                if observed is not None and observed.reset_at is not None:
                                    if sent_at + 4 * 3600 <= observed.reset_at <= sent_at + 6 * 3600:
                                        return True
                                await asyncio.sleep(2)
                            return False

                        warmup_service = LimitWarmupService(
                            warmup_repo,
                            request_logs_repo,
                            sender=StreamingLimitWarmupSender(
                                accounts_repo,
                                accounts_repo_factory=_background_accounts_repo,
                            ),
                            confirm_anthropic_prime=confirm_anthropic_prime,
                        )
                        await warmup_service.run_after_usage_refresh(
                            accounts=warmup_accounts,
                            settings=dashboard_settings,
                            before_primary=before_primary,
                            before_secondary=before_secondary,
                            after_primary=after_primary,
                            after_secondary=after_secondary,
                            anthropic_standard=anthropic_standard,
                            planner_settings=planner_settings,
                        )
                    await get_rate_limit_headers_cache().invalidate()
                    get_account_selection_cache().invalidate()
            except Exception:
                logger.exception("Usage refresh loop failed")
            finally:
                for action, details in audit_events:
                    AuditService.log_async(action, details=details)


def build_usage_refresh_scheduler() -> UsageRefreshScheduler:
    settings = get_settings()
    return UsageRefreshScheduler(
        interval_seconds=min(settings.usage_refresh_interval_seconds, 10),
        enabled=settings.usage_refresh_enabled,
    )


def _usage_refresh_accounts(accounts: list[Account]) -> list[Account]:
    return [account for account in accounts if account.provider in USAGE_REFRESH_PROVIDERS]


def _warmup_eligible_accounts(accounts: list[Account]) -> list[Account]:

    return [account for account in accounts if account.provider in {ANTHROPIC_PROVIDER_NAME, OPENAI_PROVIDER_NAME}]


@contextlib.asynccontextmanager
async def _background_accounts_repo() -> AsyncIterator[AccountsRepository]:
    async with get_background_session() as session:
        yield AccountsRepository(session)


async def reconcile_recoverable_account_statuses(
    *,
    accounts_repo: _RecoverableAccountsRepository,
    usage_repo: _LatestUsageRepository,
    accounts: list[Account],
) -> int:
    candidates = [account for account in accounts if account.status in _RECOVERABLE_ACCOUNT_STATUSES]
    if not candidates:
        return 0

    latest_primary = await usage_repo.latest_by_account(window="primary")
    latest_secondary = await usage_repo.latest_by_account(window="secondary")
    latest_monthly = await usage_repo.latest_by_account(window="monthly")

    recovered = 0
    for account in candidates:
        state = background_recovery_state_from_account(
            account=account,
            primary_entry=latest_primary.get(account.id),
            secondary_entry=_select_long_window_entry(
                account=account,
                monthly_entry=latest_monthly.get(account.id),
                secondary_entry=latest_secondary.get(account.id),
            ),
        )
        if state.status != AccountStatus.ACTIVE:
            continue
        reset_at = int(state.reset_at) if state.reset_at else None
        blocked_at = int(state.blocked_at) if state.blocked_at else None
        deactivation_reason = None
        if (
            state.status == account.status
            and deactivation_reason == account.deactivation_reason
            and reset_at == account.reset_at
            and blocked_at == account.blocked_at
        ):
            continue
        updated = await accounts_repo.update_status_if_current(
            account.id,
            state.status,
            deactivation_reason,
            reset_at,
            blocked_at=blocked_at,
            expected_status=account.status,
            expected_deactivation_reason=account.deactivation_reason,
            expected_reset_at=account.reset_at,
            expected_blocked_at=account.blocked_at,
        )
        if not updated:
            continue
        account.status = state.status
        account.deactivation_reason = deactivation_reason
        account.reset_at = reset_at
        account.blocked_at = blocked_at
        recovered += 1
    return recovered


def _select_long_window_entry(
    *,
    account: Account,
    monthly_entry: UsageHistory | None,
    secondary_entry: UsageHistory | None,
) -> UsageHistory | None:
    if monthly_entry is not None and (
        account.provider == "kimi" or capacity_for_plan(account.plan_type, "monthly") is not None
    ):
        return monthly_entry
    return secondary_entry
