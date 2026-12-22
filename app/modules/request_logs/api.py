from __future__ import annotations

import hmac
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.core.auth.dependencies import set_dashboard_error_format, validate_dashboard_session
from app.core.config.settings import get_settings
from app.core.utils.time import utcnow
from app.dependencies import RequestLogsContext, get_request_logs_context
from app.modules.request_logs.schemas import (
    FactoryUsageResponse,
    RequestLogApiKeyOption,
    RequestLogFilterOptionsResponse,
    RequestLogModelOption,
    RequestLogsResponse,
)
from app.modules.request_logs.service import RequestLogModelOption as ServiceRequestLogModelOption

router = APIRouter(
    prefix="/api/request-logs",
    tags=["dashboard"],
    dependencies=[Depends(validate_dashboard_session), Depends(set_dashboard_error_format)],
)

_MODEL_OPTION_DELIMITER = ":::"


@router.get("/anthropic-cache-summary")
async def anthropic_cache_summary(context: RequestLogsContext = Depends(get_request_logs_context)) -> dict:
    now = utcnow()
    (
        request_count,
        incomplete_count,
        input_tokens,
        creation_tokens,
        read_tokens,
    ) = await context.repository.anthropic_cache_tokens_since(now - timedelta(hours=1), now)
    return {
        "window_minutes": 60,
        "request_count": request_count,
        "incomplete_request_count": incomplete_count,
        "input_tokens": input_tokens,
        "cache_creation_tokens": creation_tokens,
        "cache_read_tokens": read_tokens,
    }


@router.get("/openai-cache-summary")
async def openai_cache_summary(
    window_minutes: int = Query(60, ge=1, le=10080),
    context: RequestLogsContext = Depends(get_request_logs_context),
) -> dict:
    now = utcnow()
    (
        request_count,
        incomplete_count,
        input_tokens,
        cached_input_tokens,
        seat_hop_sessions,
    ) = await context.repository.openai_cache_tokens_since(now - timedelta(minutes=window_minutes), now)
    cache_hit_rate = round(cached_input_tokens / input_tokens, 4) if input_tokens > 0 else 0.0
    return {
        "window_minutes": window_minutes,
        "request_count": request_count,
        "incomplete_request_count": incomplete_count,
        "input_tokens": input_tokens,
        "cached_input_tokens": cached_input_tokens,
        "cache_hit_rate": cache_hit_rate,
        "seat_hop_sessions": seat_hop_sessions,
    }


@router.get("/http-status-summary")
async def http_status_summary(
    window_minutes: int = Query(60, ge=1, le=1440),
    context: RequestLogsContext = Depends(get_request_logs_context),
) -> dict:
    now = utcnow()
    providers = await context.repository.http_status_counts_since(now - timedelta(minutes=window_minutes), now)
    return {"window_minutes": window_minutes, "providers": providers}


def _parse_model_option(value: str) -> ServiceRequestLogModelOption | None:
    raw = (value or "").strip()
    if not raw:
        return None
    if _MODEL_OPTION_DELIMITER not in raw:
        return ServiceRequestLogModelOption(model=raw, reasoning_effort=None)
    model, effort = raw.split(_MODEL_OPTION_DELIMITER, 1)
    model = model.strip()
    effort = effort.strip()
    if not model:
        return None
    return ServiceRequestLogModelOption(model=model, reasoning_effort=effort or None)


def _parse_timestamp(value: str | None, parameter: str) -> datetime | None:
    if value is None:
        return None
    try:
        try:
            seconds = float(value)
        except ValueError:
            parsed = datetime.fromisoformat(value)
        else:
            parsed = datetime.fromtimestamp(seconds, tz=timezone.utc)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError) as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid {parameter}: expected an ISO 8601 timestamp or epoch seconds",
        ) from exc


@router.get("", response_model=RequestLogsResponse)
async def list_request_logs(
    limit: int = Query(50, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    include_total: bool = Query(default=True, alias="includeTotal"),
    search: str | None = Query(default=None),
    account_id: list[str] | None = Query(default=None, alias="accountId"),
    api_key_id: list[str] | None = Query(default=None, alias="apiKeyId"),
    status: list[str] | None = Query(default=None),
    model: list[str] | None = Query(default=None),
    reasoning_effort: list[str] | None = Query(default=None, alias="reasoningEffort"),
    model_option: list[str] | None = Query(default=None, alias="modelOption"),
    since: str | None = Query(default=None),
    until: str | None = Query(default=None),
    cursor: str | None = Query(default=None),
    context: RequestLogsContext = Depends(get_request_logs_context),
) -> RequestLogsResponse:
    parsed_options: list[ServiceRequestLogModelOption] | None = None
    if model_option:
        parsed = [_parse_model_option(value) for value in model_option]
        parsed_options = [value for value in parsed if value is not None] or None
    before = None
    if cursor is not None:
        try:
            stamp, row_id = cursor.rsplit("|", 1)
            parsed_stamp = _parse_timestamp(stamp, "cursor")
            parsed_id = int(row_id)
            if parsed_stamp is None or parsed_id < 1 or offset:
                raise ValueError
            before = (parsed_stamp, parsed_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid cursor or cursor combined with offset") from exc
    page = await context.service.list_recent(
        limit=limit,
        offset=offset,
        search=search,
        since=_parse_timestamp(since, "since"),
        until=_parse_timestamp(until, "until"),
        account_ids=account_id,
        api_key_ids=api_key_id,
        model_options=parsed_options,
        models=model,
        reasoning_efforts=reasoning_effort,
        status=status,
        include_total=include_total,
        before=before,
    )
    return RequestLogsResponse(
        requests=page.requests,
        total=page.total,
        has_more=page.has_more,
        next_cursor=page.next_cursor,
    )


@router.get("/options", response_model=RequestLogFilterOptionsResponse)
async def list_request_log_filter_options(
    status: list[str] | None = Query(default=None),
    account_id: list[str] | None = Query(default=None, alias="accountId"),
    api_key_id: list[str] | None = Query(default=None, alias="apiKeyId"),
    model: list[str] | None = Query(default=None),
    reasoning_effort: list[str] | None = Query(default=None, alias="reasoningEffort"),
    model_option: list[str] | None = Query(default=None, alias="modelOption"),
    since: str | None = Query(default=None),
    until: str | None = Query(default=None),
    context: RequestLogsContext = Depends(get_request_logs_context),
) -> RequestLogFilterOptionsResponse:
    _ = status
    parsed_options: list[ServiceRequestLogModelOption] | None = None
    if model_option:
        parsed = [_parse_model_option(value) for value in model_option]
        parsed_options = [value for value in parsed if value is not None] or None
    options = await context.service.list_filter_options(
        since=_parse_timestamp(since, "since"),
        until=_parse_timestamp(until, "until"),
        account_ids=account_id,
        api_key_ids=api_key_id,
        model_options=parsed_options,
        models=model,
        reasoning_efforts=reasoning_effort,
    )
    return RequestLogFilterOptionsResponse(
        account_ids=options.account_ids,
        model_options=[
            RequestLogModelOption(model=option.model, reasoning_effort=option.reasoning_effort)
            for option in options.model_options
        ],
        api_keys=[
            RequestLogApiKeyOption(id=option.id, name=option.name, key_prefix=option.key_prefix)
            for option in options.api_keys
        ],
        statuses=options.statuses,
    )


factory_router = APIRouter(prefix="/api/factory-usage", tags=["factory"])


@factory_router.get("", response_model=FactoryUsageResponse)
async def factory_usage(
    request: Request,
    project: str = Query(min_length=1, max_length=128),
    limit: int = Query(50, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    before_id: int | None = Query(default=None, alias="beforeId", ge=1),
    since: datetime | None = Query(default=None),
    context: RequestLogsContext = Depends(get_request_logs_context),
) -> FactoryUsageResponse:
    token = get_settings().factory_usage_token
    supplied = request.headers.get("Authorization", "").encode("utf-8")
    if not token or not hmac.compare_digest(supplied, ("Bearer " + token).encode("utf-8")):
        raise HTTPException(status_code=403, detail="Factory usage access refused")
    if before_id is not None and offset:
        raise HTTPException(status_code=400, detail="Use beforeId without offset")
    return await context.service.list_factory_usage(
        project=project, limit=limit, offset=offset, before_id=before_id, since=since
    )
