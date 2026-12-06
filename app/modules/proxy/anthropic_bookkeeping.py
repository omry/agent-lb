from __future__ import annotations

import asyncio
import logging
import sys
import time
from collections.abc import AsyncIterator, Coroutine
from datetime import datetime
from typing import Any

from app.core.anthropic.models import AnthropicUsage, cache_creation_1h_tokens
from app.core.anthropic.parsing import AnthropicResponseMetadata
from app.core.identity import RequestIdentity, attach_member, get_request_identity
from app.core.utils.client_session import get_dispatch_id
from app.db.models import Account
from app.modules.api_keys.service import ApiKeysService
from app.modules.api_keys.service_data import ApiKeyData, ApiKeyUsageReservationData
from app.modules.proxy.anthropic_account_guard import AccountLeaseHolder, close_async_iterator
from app.modules.proxy.anthropic_connect_retry import UpstreamStallTimeout
from app.modules.proxy.load_balancer import LoadBalancer
from app.modules.proxy.repo_bundle import ProxyRepoFactory
from app.modules.request_logs.pending import track_request_log_task

logger = logging.getLogger(__name__)


class AnthropicBookkeepingMixin:
    _repo_factory: ProxyRepoFactory
    _load_balancer: LoadBalancer
    _pending_bookkeeping: set[asyncio.Task[None]]

    async def _persist_request_log(
        self,
        *,
        account: Account | None,
        provider_name: str,
        request_id: str,
        model: str,
        reasoning_effort: str | None = None,
        started_at: float,
        status: str,
        api_key: ApiKeyData | None,
        session_id: str | None,
        useragent: str | None,
        useragent_group: str | None,
        error_code: str | None = None,
        error_message: str | None = None,
        usage: AnthropicUsage | None = None,
        cache_creation_tier: str | None = None,
        latency_first_token_ms: int | None = None,
        unified_5h_utilization: float | None = None,
        unified_7d_utilization: float | None = None,
        unified_headers: dict[str, str] | None = None,
        quota_observed_at: datetime | None = None,
        request_kind: str = "normal",
        response_metadata: AnthropicResponseMetadata | None = None,
    ) -> None:
        task = asyncio.create_task(
            self._persist_request_log_row(
                account=account,
                provider_name=provider_name,
                request_id=request_id,
                model=model,
                reasoning_effort=reasoning_effort,
                started_at=started_at,
                status=status,
                api_key=api_key,
                session_id=session_id,
                useragent=useragent,
                useragent_group=useragent_group,
                error_code=error_code,
                error_message=error_message,
                usage=usage,
                cache_creation_tier=cache_creation_tier,
                latency_first_token_ms=latency_first_token_ms,
                identity=get_request_identity(),
                unified_5h_utilization=unified_5h_utilization,
                unified_7d_utilization=unified_7d_utilization,
                unified_headers=unified_headers,
                quota_observed_at=quota_observed_at,
                request_kind=request_kind,
                response_metadata=response_metadata,
            )
        )
        if "pytest" not in sys.modules:
            track_request_log_task(task, request_id=request_id)
            return
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            track_request_log_task(task, request_id=request_id)
            raise

    async def _persist_request_log_row(
        self,
        *,
        account: Account | None,
        provider_name: str,
        request_id: str,
        model: str,
        reasoning_effort: str | None = None,
        started_at: float,
        status: str,
        api_key: ApiKeyData | None,
        session_id: str | None,
        useragent: str | None,
        useragent_group: str | None,
        error_code: str | None = None,
        error_message: str | None = None,
        usage: AnthropicUsage | None = None,
        cache_creation_tier: str | None = None,
        latency_first_token_ms: int | None = None,
        unified_5h_utilization: float | None = None,
        unified_7d_utilization: float | None = None,
        unified_headers: dict[str, str] | None = None,
        quota_observed_at: datetime | None = None,
        identity: RequestIdentity | None = None,
        request_kind: str = "normal",
        response_metadata: AnthropicResponseMetadata | None = None,
    ) -> None:
        try:
            dispatch_id = get_dispatch_id()
            if dispatch_id:
                unified_headers = {**(unified_headers or {}), "x-agent-lb-dispatch": dispatch_id}
            latency_ms = int((time.monotonic() - started_at) * 1000)
            identity = await attach_member(identity, api_key.member_id if api_key else None)
            async with self._repo_factory() as repos:
                await repos.request_logs.add_log(
                    identity=identity,
                    account_id=account.id if account else None,
                    api_key_id=api_key.id if api_key else None,
                    request_id=request_id,
                    model=model,
                    response_model=response_metadata.response_model if response_metadata else None,
                    stop_reason=response_metadata.stop_reason if response_metadata else None,
                    stop_details_category=response_metadata.stop_details_category if response_metadata else None,
                    reasoning_effort=reasoning_effort,
                    input_tokens=usage.input_tokens if usage else None,
                    output_tokens=usage.output_tokens if usage else None,
                    cached_input_tokens=usage.cache_read_input_tokens if usage else None,
                    cache_creation_tokens=usage.cache_creation_input_tokens if usage else None,
                    cache_creation_tier=cache_creation_tier,
                    cache_read_tokens=usage.cache_read_input_tokens if usage else None,
                    latency_ms=latency_ms,
                    latency_first_token_ms=latency_first_token_ms,
                    status=status,
                    error_code=error_code,
                    error_message=error_message,
                    plan_type=account.plan_type if account else None,
                    provider=provider_name,
                    upstream_cost_usd=usage.cost if usage else None,
                    unified_5h_utilization=unified_5h_utilization,
                    unified_7d_utilization=unified_7d_utilization,
                    unified_headers=unified_headers,
                    quota_observed_at=quota_observed_at,
                    transport="http",
                    session_id=session_id,
                    useragent=useragent,
                    useragent_group=useragent_group,
                    request_kind=request_kind,
                )
        except Exception:
            logger.warning("Failed to persist Anthropic request log request_id=%s", request_id, exc_info=True)

    async def _finalize_api_key_reservation(
        self,
        reservation: ApiKeyUsageReservationData | None,
        *,
        model: str,
        usage: AnthropicUsage | None,
        cache_creation_tier: str | None = None,
    ) -> None:
        if reservation is None:
            return
        if usage is None:
            await self._release_api_key_reservation(reservation)
            return
        async with self._repo_factory() as repos:
            service = ApiKeysService(repos.api_keys)
            cached_tokens = (usage.cache_creation_input_tokens or 0) + (usage.cache_read_input_tokens or 0)
            await service.finalize_usage_reservation(
                reservation.reservation_id,
                model=model,
                input_tokens=usage.input_tokens or 0,
                output_tokens=usage.output_tokens or 0,
                cached_input_tokens=cached_tokens,
                cache_creation_input_tokens=usage.cache_creation_input_tokens or 0,
                cache_read_input_tokens=usage.cache_read_input_tokens or 0,
                cache_creation_tier=cache_creation_tier,
                cache_creation_1h_input_tokens=cache_creation_1h_tokens(usage),
            )

    async def _record_stall(
        self,
        account: Account,
        stall: UpstreamStallTimeout,
        *,
        reservation: ApiKeyUsageReservationData | None,
        provider_name: str,
        request_id: str,
        model: str,
        reasoning_effort: str | None = None,
        started_at: float,
        api_key: ApiKeyData | None,
        session_id: str | None,
        useragent: str | None,
        useragent_group: str | None,
        usage: AnthropicUsage | None,
        latency_first_token_ms: int | None,
        cache_creation_tier: str | None = None,
        unified_headers: dict[str, str] | None = None,
        quota_observed_at: datetime | None = None,
        unified_5h_utilization: float | None = None,
        unified_7d_utilization: float | None = None,
        response_metadata: AnthropicResponseMetadata | None = None,
    ) -> None:
        await self._finalize_api_key_reservation(
            reservation, model=model, usage=usage, cache_creation_tier=cache_creation_tier
        )
        await self._load_balancer.record_error(account)
        await self._persist_request_log(
            account=account,
            provider_name=provider_name,
            request_id=request_id,
            model=model,
            reasoning_effort=reasoning_effort,
            started_at=started_at,
            status="error",
            error_code=stall.code,
            error_message=str(stall),
            api_key=api_key,
            session_id=session_id,
            useragent=useragent,
            useragent_group=useragent_group,
            unified_headers=unified_headers,
            quota_observed_at=quota_observed_at,
            unified_5h_utilization=unified_5h_utilization,
            unified_7d_utilization=unified_7d_utilization,
            usage=usage,
            latency_first_token_ms=latency_first_token_ms,
            response_metadata=response_metadata,
        )

    async def _record_stream_outcome(
        self,
        *,
        account: Account,
        reservation: ApiKeyUsageReservationData | None,
        provider_name: str,
        request_id: str,
        model: str,
        reasoning_effort: str | None = None,
        started_at: float,
        status: str,
        error_code: str | None = None,
        error_message: str | None = None,
        api_key: ApiKeyData | None,
        session_id: str | None,
        useragent: str | None,
        useragent_group: str | None,
        usage: AnthropicUsage | None,
        latency_first_token_ms: int | None,
        cache_creation_tier: str | None = None,
        unified_headers: dict[str, str] | None = None,
        quota_observed_at: datetime | None = None,
        unified_5h_utilization: float | None = None,
        unified_7d_utilization: float | None = None,
        response_metadata: AnthropicResponseMetadata | None = None,
        shielded: bool = False,
    ) -> None:
        log_coro = self._persist_request_log(
            account=account,
            provider_name=provider_name,
            request_id=request_id,
            model=model,
            reasoning_effort=reasoning_effort,
            started_at=started_at,
            status=status,
            error_code=error_code,
            error_message=error_message,
            api_key=api_key,
            session_id=session_id,
            useragent=useragent,
            useragent_group=useragent_group,
            unified_5h_utilization=unified_5h_utilization,
            unified_7d_utilization=unified_7d_utilization,
            unified_headers=unified_headers,
            quota_observed_at=quota_observed_at,
            usage=usage,
            cache_creation_tier=cache_creation_tier,
            latency_first_token_ms=latency_first_token_ms,
            response_metadata=response_metadata,
        )
        fin_coro = self._finalize_api_key_reservation(
            reservation,
            model=model,
            usage=usage,
            cache_creation_tier=cache_creation_tier,
        )
        if shielded:
            await self._shielded(log_coro)
            await self._shielded(fin_coro)
            return
        await log_coro
        await fin_coro

    async def _release_on_early_disconnect(
        self,
        body: AsyncIterator[bytes],
        reservation: ApiKeyUsageReservationData | None,
        lease_holder: AccountLeaseHolder | None = None,
        close_target: AsyncIterator[bytes] | None = None,
    ) -> AsyncIterator[bytes]:
        forwarded = False
        try:
            async for chunk in body:
                forwarded = True
                yield chunk
        except asyncio.CancelledError:
            if not forwarded and reservation is not None:
                await self._shielded(self._release_api_key_reservation(reservation))
            raise
        finally:
            await close_async_iterator(body)
            await close_async_iterator(close_target)
            if lease_holder is not None:
                await lease_holder.release()

    async def _shielded(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(work)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            self._pending_bookkeeping.add(task)
            task.add_done_callback(self._bookkeeping_finished)
            raise

    def _bookkeeping_finished(self, task: asyncio.Task[None]) -> None:
        self._pending_bookkeeping.discard(task)
        try:
            task.result()
        except asyncio.CancelledError:
            logger.warning("Anthropic bookkeeping task cancelled")
        except Exception:
            logger.warning("Anthropic bookkeeping task failed", exc_info=True)

    async def _release_api_key_reservation(self, reservation: ApiKeyUsageReservationData | None) -> None:
        if reservation is None:
            return
        async with self._repo_factory() as repos:
            service = ApiKeysService(repos.api_keys)
            await service.release_usage_reservation(reservation.reservation_id)
