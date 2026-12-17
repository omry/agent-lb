from __future__ import annotations

from datetime import date, datetime

from pydantic import BaseModel, Field

from app.modules.shared.schemas import DashboardModel


class FederationMirrorUsageWindow(BaseModel):
    window: str
    used_percent: float
    reset_at: int | None = None
    window_minutes: int | None = None
    recorded_at: datetime
    credits_has: bool | None = None
    credits_unlimited: bool | None = None
    credits_balance: float | None = None


class FederationMirrorAdditionalUsageWindow(BaseModel):
    limit_name: str
    metered_feature: str
    quota_key: str | None = None
    window: str
    used_percent: float
    reset_at: int | None = None
    window_minutes: int | None = None
    recorded_at: datetime


class FederationMirrorAccount(BaseModel):
    account_id: str
    provider: str
    alias: str | None = None
    email: str
    status: str
    plan_type: str
    chatgpt_account_id: str | None = None
    access_token: str = Field(repr=False)
    expires_at_ms: int | None = None
    owner_stale: bool = False
    subscription_status: str | None = None
    deactivation_reason: str | None = None
    reset_at: int | None = None
    blocked_at: int | None = None
    usage_windows: list[FederationMirrorUsageWindow] = Field(default_factory=list)
    additional_usage_windows: list[FederationMirrorAdditionalUsageWindow] = Field(default_factory=list)


class FederationMirrorResponse(BaseModel):
    instance_id: str
    accounts: list[FederationMirrorAccount]
    present_account_ids: set[str] | None = None


class FederationUsageDayRollup(BaseModel):
    day: date
    account_id: str
    provider: str
    requests: int = Field(ge=0)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    cache_read_tokens: int = Field(ge=0)
    cost: float = Field(ge=0)
    session_count: int = Field(ge=0)
    last_request_at: datetime | None = None


class FederationPushRequest(BaseModel):
    instance_id: str = Field(min_length=1)
    accounts: list[FederationMirrorAccount]


class FederationPushSkip(BaseModel):
    account_id: str
    reason: str


class FederationPushResponse(BaseModel):
    source: str
    accepted: list[str]
    skipped: list[FederationPushSkip]
    removed: list[str]
    usage: list[FederationUsageDayRollup]


class FederationUsageReportRequest(BaseModel):
    instance_id: str = Field(min_length=1)
    rollups: list[FederationUsageDayRollup]


class FederationUsageReportResponse(BaseModel):
    instance_id: str
    accepted: int
    reported_at: datetime


class FederationUsageTotals(DashboardModel):
    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost: float = 0


class FederationUsageAccount(DashboardModel):
    account_id: str
    provider: str
    requests: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cost: float
    session_count: int
    last_request_at: datetime | None = None
    reported_at: datetime | None = None


class FederationUsageDay(DashboardModel):
    day: date
    totals: FederationUsageTotals
    accounts: list[FederationUsageAccount]


class FederationUsageInstance(DashboardModel):
    instance_id: str
    totals: FederationUsageTotals
    days: list[FederationUsageDay]


class FederationUsageInstancesResponse(DashboardModel):
    window_days: int
    instances: list[FederationUsageInstance]


class FederationMirrorStatus(DashboardModel):
    enabled: bool
    interval_seconds: int
    last_success_at: datetime | None = None
    last_attempt_at: datetime | None = None
    consecutive_failures: int
    last_error: str | None = None


class FederationUsagePushStatus(DashboardModel):
    last_success_at: datetime | None = None
    last_error: str | None = None


class FederationAccountCounts(DashboardModel):
    owned: int
    mirrored: int
    owner_stale: int


class FederationPushReceiverStatus(DashboardModel):
    sync_state: str = "absent"
    last_accepted_at: datetime | None = None
    last_rejected_at: datetime | None = None
    last_rejected_status: int | None = None
    last_rejected_reason: str | None = None
    last_rejected_detail: str | None = None
    rejection_count: int = 0


class FederationStatusResponse(DashboardModel):
    local_instance_id: str
    token_configured: bool
    peer_url: str | None = None
    mirror: FederationMirrorStatus
    usage_push: FederationUsagePushStatus
    push_receiver: FederationPushReceiverStatus = Field(default_factory=FederationPushReceiverStatus)
    accounts: FederationAccountCounts


class FederationAuthPayload(BaseModel):
    access_token: str = Field(repr=False)
    refresh_token: str = Field(repr=False)
    id_token: str | None = Field(default=None, repr=False)
    expires_at_ms: int | None = None
    provider: str
    email: str
    alias: str | None = None
    status: str
    plan_type: str
    chatgpt_account_id: str | None = None


class FederationCheckoutRequest(BaseModel):
    account_id: str
    taker_instance_id: str
    nonce: str


class FederationCheckoutResponse(BaseModel):
    account_id: str
    nonce: str
    owner_instance_id: str
    auth: FederationAuthPayload


class FederationCheckoutConfirmRequest(BaseModel):
    nonce: str


class FederationTransferStatusResponse(BaseModel):
    account_id: str
    nonce: str
    state: str


class FederationCheckinRequest(BaseModel):
    caller_instance_id: str
    account_id: str
    nonce: str
    auth: FederationAuthPayload


class FederationCheckoutExecuteRequest(BaseModel):
    account_id: str


class FederationCheckoutExecuteResponse(BaseModel):
    account_id: str
    nonce: str
    owner_instance: str
    confirmed: bool


class FederationCheckinExecuteRequest(BaseModel):
    account_id: str


class FederationCheckinExecuteResponse(BaseModel):
    account_id: str
    nonce: str
    settled: bool


class FederationAbortResponse(BaseModel):
    state: str


class FederationTransferStateResponse(BaseModel):
    state: str


class FederationAbortRequest(BaseModel):
    account_id: str
    direction: str
    caller_instance_id: str


_INSTANCE_ID_PATTERN = r"^[A-Za-z0-9_.:-]{1,64}$"
_REQUEST_LOG_BATCH_LIMIT = 500

CALLER_USER_MAX_LENGTH = 32
CALLER_USER_SOURCE_MAX_LENGTH = 32
CALLER_MACHINE_MAX_LENGTH = 48
CALLER_MACHINE_SOURCE_MAX_LENGTH = 16
CALLER_SEAT_MAX_LENGTH = 64
ROOM_MAX_LENGTH = 128


class FederationRequestLogRow(BaseModel):
    source_row_id: int
    account_id: str | None = None
    provider: str
    api_key_id: str | None = None
    session_id: str | None = None
    client_session_id: str | None = None
    caller_user: str | None = Field(default=None, max_length=CALLER_USER_MAX_LENGTH)
    caller_user_source: str | None = Field(default=None, max_length=CALLER_USER_SOURCE_MAX_LENGTH)
    caller_machine: str | None = Field(default=None, max_length=CALLER_MACHINE_MAX_LENGTH)
    caller_machine_source: str | None = Field(default=None, max_length=CALLER_MACHINE_SOURCE_MAX_LENGTH)
    caller_seat: str | None = Field(default=None, max_length=CALLER_SEAT_MAX_LENGTH)
    room: str | None = Field(default=None, max_length=ROOM_MAX_LENGTH)
    job_id: str | None = Field(default=None, max_length=160)
    lane: str | None = Field(default=None, max_length=128)
    thread_id: str | None = Field(default=None, max_length=256)
    task_class: str | None = Field(default=None, max_length=64)
    unified_5h_utilization: float | None = None
    unified_7d_utilization: float | None = None
    request_id: str
    request_kind: str
    requested_at: datetime
    model: str
    response_model: str | None = None
    stop_reason: str | None = None
    stop_details_category: str | None = None
    plan_type: str | None = None
    source: str | None = None
    useragent: str | None = None
    useragent_group: str | None = None
    transport: str | None = None
    service_tier: str | None = None
    requested_service_tier: str | None = None
    actual_service_tier: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_input_tokens: int | None = None
    cache_creation_tokens: int | None = None
    cache_creation_tier: str | None = Field(default=None, max_length=2)
    cache_read_tokens: int | None = None
    reasoning_tokens: int | None = None
    cost_usd: float | None = None
    reasoning_effort: str | None = None
    latency_ms: int | None = None
    latency_first_token_ms: int | None = None
    status: str
    error_code: str | None = None
    error_message: str | None = None
    failure_phase: str | None = None
    failure_detail: str | None = None
    failure_exception_type: str | None = None
    upstream_status_code: int | None = None
    upstream_error_code: str | None = None
    bridge_stage: str | None = None
    upstream_proxy_route_mode: str | None = None
    upstream_proxy_pool_id: str | None = None
    upstream_proxy_endpoint_id: str | None = None
    upstream_proxy_fallback_used: bool | None = None
    upstream_proxy_fail_closed_reason: str | None = None


class FederationRequestLogsRequest(BaseModel):
    instance_id: str = Field(pattern=_INSTANCE_ID_PATTERN)
    rows: list[FederationRequestLogRow] = Field(max_length=_REQUEST_LOG_BATCH_LIMIT)


class FederationRequestLogsResponse(BaseModel):
    accepted: int
    skipped: int
    max_source_row_id: int
