from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request

from app.core.auth.dependencies import set_dashboard_error_format, validate_dashboard_session
from app.dependencies import FederationContext, UsageContext, get_federation_context, get_usage_context
from app.modules.federation.schemas import FederationUsageInstancesResponse
from app.modules.shared.dashboard_reads import DashboardRead
from app.modules.usage.gemini_sources import gemini_usage
from app.modules.usage.gemini_usage_repository import GeminiUsageRepository
from app.modules.usage.schemas import (
    CallerUsageResponse,
    GeminiUsageResponse,
    UsageHistoryResponse,
    UsageSummaryResponse,
    UsageWindowResponse,
)

_usage_summary = DashboardRead[UsageSummaryResponse]()

router = APIRouter(
    prefix="/api/usage",
    tags=["dashboard"],
    dependencies=[Depends(validate_dashboard_session), Depends(set_dashboard_error_format)],
)


@router.get("/instances", response_model=FederationUsageInstancesResponse)
async def get_usage_instances(
    context: FederationContext = Depends(get_federation_context),
) -> FederationUsageInstancesResponse:
    return await context.service.get_usage_instances()


@router.get("/summary", response_model=UsageSummaryResponse)
async def get_usage_summary(
    request: Request,
    provider: str | None = Query(None, min_length=1, max_length=64),
    context: UsageContext = Depends(get_usage_context),
) -> UsageSummaryResponse:
    return await _usage_summary.run(request, lambda: context.service.get_usage_summary(provider))


@router.get("/gemini", response_model=GeminiUsageResponse)
async def get_gemini_usage(
    context: UsageContext = Depends(get_usage_context),
) -> GeminiUsageResponse:
    return await gemini_usage(GeminiUsageRepository(context.session))


@router.get("/callers", response_model=CallerUsageResponse)
async def get_usage_callers(
    hours: int = Query(24, ge=1, le=168),
    context: UsageContext = Depends(get_usage_context),
) -> CallerUsageResponse:
    return await context.service.get_usage_callers(hours)


@router.get("/history", response_model=UsageHistoryResponse)
async def get_usage_history(
    hours: int = Query(24, ge=1, le=168),
    context: UsageContext = Depends(get_usage_context),
) -> UsageHistoryResponse:
    return await context.service.get_usage_history(hours)


@router.get("/window", response_model=UsageWindowResponse)
async def get_usage_window(
    window: str = Query("primary", pattern="^(primary|secondary)$"),
    context: UsageContext = Depends(get_usage_context),
) -> UsageWindowResponse:
    return await context.service.get_usage_window(window)
