from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class UsageHistorySnapshot:
    id: int
    account_id: str
    used_percent: float
    recorded_at: datetime
    reset_at: float | None
    window_minutes: int | None
