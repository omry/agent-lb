from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Any

from anyio import CancelScope

from app.core.auth.refresh import RefreshError
from app.core.balancer.types import UpstreamError
from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.exceptions import ProxyModelNotAllowed
from app.core.providers.gemini import GEMINI_PROVIDER_NAME
from app.core.providers.gemini_models import GEMINI_NEON_MODEL, GeminiModel, get_gemini_model_registry
from app.core.resilience.circuit_breaker import (
    CircuitBreaker,
    CircuitBreakerOpenError,
    get_circuit_breaker_for_account,
)
from app.db.models import Account, AccountStatus, StickySessionKind
from app.modules.accounts.auth_manager import AccountNotOwnedError, AuthManager
from app.modules.accounts.gemini_project import GEMINI_TERMS_DISABLED_CODE
from app.modules.api_keys.service_data import ApiKeyData, ApiKeyUsageReservationData
from app.modules.proxy.account_cache import get_account_selection_cache
from app.modules.proxy.gemini_affinity import gemini_sticky_key
from app.modules.proxy.gemini_auxiliary_pool import GeminiAuxiliaryPool
from app.modules.proxy.gemini_code_assist import CodeAssistGeminiUpstream
from app.modules.proxy.gemini_errors import GeminiGatewayError
from app.modules.proxy.gemini_fake_upstream import FakeGeminiUpstream
from app.modules.proxy.gemini_rater_cache import GeminiRaterCache
from app.modules.proxy.gemini_request import (
    antigravity_auxiliary_model,
    gemini_session_id,
    normalized_request,
)
from app.modules.proxy.gemini_runaway_guard import GeminiRunawayGuard
from app.modules.proxy.gemini_stream import GeminiResponseMetadata, GeminiUsage
from app.modules.proxy.gemini_system_prefix import stabilize_system_instruction
from app.modules.proxy.gemini_upstream import GeminiUpstream, GeminiUpstreamCall, GeminiUpstreamError
from app.modules.proxy.gemini_usage_log import (
    gemini_accounts_scope,
    gemini_repo_factory,
    gemini_usage_budget,
    record_gemini_circuit_outcome,
    record_gemini_failure,
    record_gemini_finish,
    record_gemini_gateway_error,
    release_gemini_resources,
    scoped_account_ids,
    settle_gemini_reservation,
)
from app.modules.proxy.gemini_validation import validation_failure_code
from app.modules.proxy.load_balancer import LoadBalancer
from app.modules.proxy.pool_exhaustion import gemini_terminal
from app.modules.proxy.request_admission import enforce_request_limits
from app.modules.proxy.request_policy import validate_model_access
from app.modules.proxy.runtime_state import AccountLease

logger = logging.getLogger(__name__)

MAX_ACCOUNT_ATTEMPTS = 3
_UNSERVABLE_STATUSES = frozenset({AccountStatus.DEACTIVATED, AccountStatus.REAUTH_REQUIRED})


def configured_upstream() -> GeminiUpstream:
    if get_settings().gemini_upstream == "fake":
        return FakeGeminiUpstream()
    return CodeAssistGeminiUpstream()


@dataclass(slots=True)
class GeminiAttempt:
    api_key: ApiKeyData | None
    choice: GeminiModel
    reasoning_effort: str
    useragent: str | None
    reservation: ApiKeyUsageReservationData | None
    account: Account
    first_chunk: dict[str, Any] | None
    rest: AsyncGenerator[dict[str, Any], None]
    started_at: float
    first_token_at: float | None
    session_id: str | None = None
    account_lease: AccountLease | None = None
    circuit_breaker: CircuitBreaker | None = None
    circuit_probe: bool = False
    finished: bool = False


class GeminiGateway:
    def __init__(self) -> None:
        self._load_balancer = LoadBalancer(gemini_repo_factory)
        self._encryptor = TokenEncryptor()
        self._auxiliary = GeminiAuxiliaryPool()
        self._guard = GeminiRunawayGuard()
        self._rater_cache = GeminiRaterCache()

    async def require_pool(self, api_key: ApiKeyData | None) -> None:
        scoped = scoped_account_ids(api_key)
        async with gemini_repo_factory() as repos:
            servable = any(
                account.provider == GEMINI_PROVIDER_NAME
                and account.status not in _UNSERVABLE_STATUSES
                and (scoped is None or account.id in scoped)
                for account in await repos.accounts.list_accounts()
            )
        if not servable:
            raise GeminiGatewayError(503, "No Gemini account is connected to agent-lb.", code="no_gemini_account")

    async def open(
        self,
        *,
        api_key: ApiKeyData | None,
        choice: GeminiModel,
        body: dict[str, Any],
        raw_size: int,
        useragent: str | None,
    ) -> GeminiAttempt:
        raw_cascade = body.get("cascade_id") or body.get("cascadeId")
        body = normalized_request(body)
        stabilize_system_instruction(body)
        auxiliary = antigravity_auxiliary_model(body)
        access_model = choice.canonical_model
        if auxiliary == choice:
            try:
                validate_model_access(api_key, GEMINI_NEON_MODEL)
            except ProxyModelNotAllowed:
                pass
            else:
                access_model = GEMINI_NEON_MODEL
        validate_model_access(api_key, access_model)
        if auxiliary is not None and not choice.auxiliary:
            choice = auxiliary
        sticky_key = gemini_sticky_key(
            choice.canonical_model,
            body,
            cascade_id=raw_cascade if isinstance(raw_cascade, str) else None,
        )
        if sticky_key is not None and "sessionId" not in body:
            body["sessionId"] = sticky_key[:128]
        if choice.auxiliary:
            self._rater_cache.apply(sticky_key, body)
        try:
            effort = self._guard.prepare(body, choice)
        except GeminiGatewayError as exc:
            if exc.code == "runaway_loop_breaker":
                config = body.get("generationConfig")
                thinking = config.get("thinkingConfig") if isinstance(config, dict) else None
                level = thinking.get("thinkingLevel") if isinstance(thinking, dict) else None
                await record_gemini_gateway_error(
                    api_key=api_key,
                    model=choice.canonical_model,
                    reasoning_effort=level if isinstance(level, str) else choice.effort,
                    useragent=useragent,
                    session_id=gemini_session_id(body),
                    error_code=exc.code,
                    error_message=exc.message,
                    status_code=exc.status_code,
                )
            raise
        reservation = await enforce_request_limits(
            api_key,
            request_model=choice.canonical_model,
            request_service_tier=None,
            request_usage_budget=gemini_usage_budget(body, raw_size),
            provider=GEMINI_PROVIDER_NAME,
            access_model=access_model,
        )
        try:
            return await self._attempt(api_key, choice, body, effort, useragent, reservation, sticky_key)
        except BaseException:
            with CancelScope(shield=True):
                await settle_gemini_reservation(reservation, model=choice.canonical_model, usage=None)
            raise

    async def _attempt(
        self,
        api_key: ApiKeyData | None,
        choice: GeminiModel,
        body: dict[str, Any],
        effort: str,
        useragent: str | None,
        reservation: ApiKeyUsageReservationData | None,
        sticky_key: str | None,
    ) -> GeminiAttempt:
        excluded: set[str] = set()
        refreshed: set[str] = set()
        last_error: GeminiGatewayError | None = None
        retry_account: Account | None = None
        retry_lease: AccountLease | None = None
        selections = 0
        session_id = gemini_session_id(body)
        while retry_account is not None or selections < MAX_ACCOUNT_ATTEMPTS:
            account_lease: AccountLease | None = None
            if retry_account is not None:
                account = retry_account
                account_lease = retry_lease
                retry_account = None
                retry_lease = None
            else:
                selections += 1
                if choice.auxiliary:
                    account = await self._auxiliary.select(
                        api_key, choice.canonical_model, excluded, last_error, sticky_key=sticky_key
                    )
                else:
                    account, account_lease = await self._select(
                        api_key, choice.canonical_model, excluded, last_error, sticky_key
                    )
            circuit_breaker: CircuitBreaker | None = None
            circuit_probe = False
            handed_off = False
            try:
                upstream = configured_upstream()
                started_at = time.monotonic()
                try:
                    access_token = await self._access_token(account, force=account.id in refreshed)
                except GeminiGatewayError as exc:
                    last_error = exc
                    excluded.add(account.id)
                    continue
                circuit_breaker = get_circuit_breaker_for_account(
                    account.id, get_settings(), provider=GEMINI_PROVIDER_NAME
                )
                if circuit_breaker is not None:
                    try:
                        circuit_probe = await circuit_breaker.pre_call_check()
                    except CircuitBreakerOpenError:
                        last_error = GeminiGatewayError(
                            503, "Gemini account circuit breaker is open.", code="upstream_circuit_open"
                        )
                        excluded.add(account.id)
                        continue
                call = GeminiUpstreamCall(
                    model=choice.canonical_model,
                    effort=effort,
                    body=body,
                    access_token=access_token,
                    project_id=account.workspace_id,
                    account_id=account.id,
                )
                stream = upstream.stream(call)
                try:
                    try:
                        first: dict[str, Any] = await anext(stream)
                    except StopAsyncIteration as exc:
                        raise GeminiUpstreamError(
                            502, "Gemini upstream stream ended without any chunks.", kind="transient"
                        ) from exc
                except asyncio.CancelledError:
                    self._guard.record(session_id=session_id, model=choice.canonical_model, failed=True)
                    with CancelScope(shield=True):
                        await record_gemini_failure(
                            api_key, account, choice.canonical_model, effort, useragent, None, started_at, session_id
                        )
                    raise
                except GeminiUpstreamError as exc:
                    self._guard.record(session_id=session_id, model=choice.canonical_model, failed=True)
                    await record_gemini_failure(
                        api_key, account, choice.canonical_model, effort, useragent, exc, started_at, session_id
                    )
                    await record_gemini_circuit_outcome(circuit_breaker, error=exc)
                    last_error = GeminiGatewayError(
                        exc.status_code, exc.message, code=f"upstream_{exc.kind}", retry_at=exc.reset_at
                    )
                    if exc.kind == "auth" and account.id not in refreshed:
                        refreshed.add(account.id)
                        retry_account = account
                        retry_lease = account_lease
                        account_lease = None
                        continue
                    if not await self._mark_failure(account, choice, exc):
                        raise last_error from exc
                    excluded.add(account.id)
                    continue
                handed_off = True
                return GeminiAttempt(
                    api_key=api_key,
                    choice=choice,
                    reasoning_effort=effort,
                    useragent=useragent,
                    reservation=reservation,
                    account=account,
                    first_chunk=first,
                    rest=stream,
                    started_at=started_at,
                    first_token_at=time.monotonic(),
                    session_id=session_id,
                    account_lease=account_lease,
                    circuit_breaker=circuit_breaker,
                    circuit_probe=circuit_probe,
                )
            finally:
                if not handed_off:
                    with CancelScope(shield=True):
                        await release_gemini_resources(
                            self._load_balancer, account_lease, circuit_breaker, circuit_probe
                        )
        raise last_error or GeminiGatewayError(
            503, "No Gemini account could serve this request.", code="no_gemini_account"
        )

    async def _select(
        self,
        api_key: ApiKeyData | None,
        model: str,
        excluded: set[str],
        last_error: GeminiGatewayError | None,
        sticky_key: str | None,
    ) -> tuple[Account, AccountLease | None]:
        selection = await self._load_balancer.select_account(
            sticky_key=sticky_key,
            sticky_kind=StickySessionKind.CODEX_SESSION if sticky_key else None,
            model=model,
            provider=GEMINI_PROVIDER_NAME,
            account_ids=scoped_account_ids(api_key),
            exclude_account_ids=excluded,
            routing_strategy="usage_weighted",
            prefer_earlier_reset_accounts=True,
            hold_sticky_until_exhausted=True,
            lease_kind="stream",
            is_unauthenticated=api_key is None,
        )
        if selection.account is not None:
            return selection.account, selection.lease
        if last_error is not None:
            raise last_error
        retry_at = selection.retry_at.timestamp() if selection.retry_at is not None else None
        if terminal := gemini_terminal(selection, retry_at):
            raise GeminiGatewayError(429, terminal[0], code="QUOTA_EXHAUSTED", retry_at=retry_at, headers=terminal[1])
        message = selection.error_message or "No Gemini account is available."
        if message == "No available accounts" or (
            selection.error_code == "no_accounts" and "human headroom reserved" not in message
        ):
            message = "No Gemini account is connected to agent-lb."
        raise GeminiGatewayError(503, message, code=selection.error_code or "no_gemini_account", retry_at=retry_at)

    async def _access_token(self, account: Account, *, force: bool) -> str:
        try:
            async with gemini_repo_factory() as repos:
                latest = await repos.accounts.get_by_id(account.id)
                if latest is None:
                    raise GeminiGatewayError(503, "The selected Gemini account no longer exists.", code="account_gone")
                manager = AuthManager(repos.accounts, refresh_repo_factory=gemini_accounts_scope)
                fresh = await manager.ensure_fresh(latest, force=force)
                return self._encryptor.decrypt(fresh.access_token_encrypted)
        except AccountNotOwnedError as exc:
            raise GeminiGatewayError(
                503, "Gemini accounts are served only by their own agent-lb.", code="account_not_owned"
            ) from exc
        except RefreshError as exc:
            raise GeminiGatewayError(503, "The Gemini account sign-in needs renewal.", code=exc.code) from exc

    async def _mark_failure(self, account: Account, choice: GeminiModel, exc: GeminiUpstreamError) -> bool:
        if choice.auxiliary and self._auxiliary.record_failure(account.id, choice.canonical_model, exc):
            return True
        error: UpstreamError = {"message": exc.message}
        if exc.reset_at is not None:
            error["quota_reset_at"] = math.ceil(exc.reset_at)
        if exc.kind == "rate_limit":
            await self._load_balancer.mark_rate_limit(account, error)
            return True
        if exc.kind == "quota":
            await self._load_balancer.mark_quota_exceeded(account, error)
            return True
        if exc.kind == "terms_disabled":
            await self._load_balancer.mark_permanent_failure(account, GEMINI_TERMS_DISABLED_CODE)
            logger.error(
                "gemini_account_terms_disabled alert=true account_id=%s status=%s", account.id, exc.status_code
            )
            return True
        if exc.kind == "validation_required":
            await self._load_balancer.mark_permanent_failure(account, validation_failure_code(exc.validation_url))
            logger.error(
                "gemini_account_validation_required alert=true account_id=%s validation_url=%s",
                account.id,
                exc.validation_url,
            )
            return True
        if exc.kind == "model_ineligible":
            get_gemini_model_registry().evict_account_model(account.id, choice.canonical_model)
            get_account_selection_cache().invalidate()
            return True
        if exc.kind == "invalid_request":
            if exc.status_code == 403:
                await self._load_balancer.record_error(account)
            return False
        await self._load_balancer.record_error(account)
        return exc.kind == "transient"

    async def finish(
        self,
        attempt: GeminiAttempt,
        usage: GeminiUsage | None,
        *,
        error: GeminiUpstreamError | None = None,
        cancelled: bool = False,
        metadata: GeminiResponseMetadata | None = None,
    ) -> None:
        if attempt.finished:
            return
        attempt.finished = True
        try:
            await record_gemini_finish(
                api_key=attempt.api_key,
                account=attempt.account,
                model=attempt.choice.canonical_model,
                reasoning_effort=attempt.reasoning_effort,
                useragent=attempt.useragent,
                usage=usage,
                started_at=attempt.started_at,
                first_token_at=attempt.first_token_at,
                session_id=attempt.session_id,
                error=error,
                cancelled=cancelled,
                metadata=metadata,
            )
            self._guard.record(
                session_id=attempt.session_id,
                model=attempt.choice.canonical_model,
                usage=usage,
                failed=error is not None or cancelled,
            )
            await record_gemini_circuit_outcome(attempt.circuit_breaker, error=error, cancelled=cancelled)
            if error is not None:
                await self._mark_failure(attempt.account, attempt.choice, error)
            elif not cancelled:
                await self._load_balancer.record_success(attempt.account)
        finally:
            with CancelScope(shield=True):
                probe = attempt.circuit_probe
                attempt.circuit_probe = False
                lease = attempt.account_lease
                attempt.account_lease = None
                await release_gemini_resources(self._load_balancer, lease, attempt.circuit_breaker, probe)
                await settle_gemini_reservation(attempt.reservation, model=attempt.choice.canonical_model, usage=usage)
