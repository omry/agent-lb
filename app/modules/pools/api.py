from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from app.core.auth.dependencies import set_dashboard_error_format, validate_dashboard_session
from app.core.errors import dashboard_error
from app.core.utils.time import utcnow
from app.dependencies import AccountsContext, get_accounts_context
from app.modules.pools import reservations
from app.modules.pools.cli_seats import SeatAccountsResponse, read_seat_accounts
from app.modules.pools.pace_service import build_pace
from app.modules.pools.plan import build_plan, load_plan_inputs
from app.modules.pools.schemas import PoolsResponse
from app.modules.pools.service import PoolsService
from app.modules.request_logs.repository import RequestLogsRepository

router = APIRouter(
    prefix="/api/pools",
    tags=["dashboard"],
    dependencies=[Depends(validate_dashboard_session), Depends(set_dashboard_error_format)],
)


@router.get("", response_model=PoolsResponse)
async def list_pools(
    context: AccountsContext = Depends(get_accounts_context),
) -> PoolsResponse:
    summaries = await context.service.list_accounts()
    response = await PoolsService(context.service, RequestLogsRepository(context.session)).get_pools(
        summaries=summaries
    )
    shadow = await build_pace(summaries, context.session, response.generated_at)
    return response.model_copy(
        update={
            "pools": [
                pool.model_copy(update={"pace": shadow["pools"][pool.provider]})
                if pool.id in {"anthropic-general", "openai-codex"} and pool.provider in shadow["pools"]
                else pool.model_copy(update={"pace": shadow["pools"][pool.id]})
                if pool.id in shadow["pools"]
                else pool
                for pool in response.pools
            ]
        }
    )


@router.get("/pace")
async def shadow_pace(context: AccountsContext = Depends(get_accounts_context)):
    return await build_pace(await context.service.list_accounts(), context.session, utcnow())


@router.get("/plan")
async def account_plan(context: AccountsContext = Depends(get_accounts_context)):
    try:
        pools = await PoolsService(context.service, RequestLogsRepository(context.session)).get_pools()
        table, costs = load_plan_inputs()
        return build_plan(pools, table, costs)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return JSONResponse(
            status_code=503,
            content=dashboard_error("account_plan_unavailable", "Account plan inputs are unavailable or invalid"),
        )


@router.get("/seat-accounts", response_model=SeatAccountsResponse)
async def list_seat_accounts() -> SeatAccountsResponse:

    return read_seat_accounts()


@router.post("/reservations")
def create_reservation(body: reservations.ReservationRequest) -> dict:
    return reservations.reserve(body)


@router.post("/reservations/{reservation_id}/heartbeat")
def heartbeat_reservation(reservation_id: str, body: reservations.HeartbeatRequest):
    status, content = reservations.heartbeat(reservation_id, body)
    return JSONResponse(status_code=status, content=content)


@router.post("/reservations/{reservation_id}/release")
def release_reservation(reservation_id: str, body: reservations.ReleaseRequest):
    status, content = reservations.release(reservation_id, body)
    return JSONResponse(status_code=status, content=content)


@router.get("/reservations")
def list_reservations() -> dict:
    return reservations.snapshot()
