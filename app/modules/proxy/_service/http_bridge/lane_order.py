from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, TypeVar

_LANE_TERMINAL_EVENT_TYPES = frozenset({"response.failed", "response.incomplete"})


class LaneRequest(Protocol):
    response_id: str | None
    draining_until_terminal: bool


LaneRequestT = TypeVar("LaneRequestT", bound=LaneRequest)


def lane_event_request(pending_requests: Sequence[LaneRequestT], event_type: str | None) -> LaneRequestT | None:
    if event_type == "error":
        unacknowledged = [request_state for request_state in pending_requests if request_state.response_id is None]
        return unacknowledged[0] if len(unacknowledged) == 1 else None
    if event_type is None or not event_type.startswith("response.") or event_type in _LANE_TERMINAL_EVENT_TYPES:
        return None
    return next((request_state for request_state in pending_requests if request_state.response_id), None)


def lane_is_busy(pending_requests: Sequence[LaneRequestT], request_state: LaneRequestT) -> bool:
    return any(pending is not request_state and pending.response_id is not None for pending in pending_requests)


def is_notice_event(event_type: str | None) -> bool:
    return event_type != "error" and not (event_type or "").startswith("response.")


def abandon_closes_socket(
    pending_requests: Sequence[LaneRequestT],
    request_state: LaneRequestT,
    *,
    error_code: str | None,
) -> bool:
    if request_state.response_id is not None:
        return False
    if error_code is not None or len(pending_requests) == 1:
        return True
    position = next(index for index, pending in enumerate(pending_requests) if pending is request_state)
    later_requests = list(pending_requests)[position + 1 :]
    return any(later.response_id is None and not later.draining_until_terminal for later in later_requests)
