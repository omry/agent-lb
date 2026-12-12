from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class PushRejectionRecord:
    rejected_at: datetime
    status_code: int
    reason: str
    detail: str


def push_health_path(sources_path: Path) -> Path:
    return sources_path.with_name("federation-push-health.json")


def _iso_utc(value: datetime) -> str:
    utc = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return utc.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_utc(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def load_push_health(sources_path: Path) -> dict[str, Any]:
    path = push_health_path(sources_path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _save_push_health(sources_path: Path, data: dict[str, Any]) -> None:
    path = push_health_path(sources_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".federation-push-health-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(data, stream, indent=2, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def record_push_rejection(
    sources_path: Path,
    *,
    status_code: int,
    reason: str,
    detail: str,
    now: datetime | None = None,
) -> None:
    at = now or datetime.now(UTC)
    data = load_push_health(sources_path)
    count = data.get("rejection_count")
    next_count = count + 1 if isinstance(count, int) and count >= 0 else 1
    data.update(
        {
            "last_rejected_at": _iso_utc(at),
            "last_rejected_status": int(status_code),
            "last_rejected_reason": reason,
            "last_rejected_detail": detail,
            "rejection_count": next_count,
        }
    )
    try:
        _save_push_health(sources_path, data)
    except OSError:
        return


def record_push_acceptance(
    sources_path: Path,
    *,
    owner_instance: str,
    now: datetime | None = None,
) -> None:
    at = now or datetime.now(UTC)
    iso = _iso_utc(at)
    data = load_push_health(sources_path)
    accepted_by_owner = data.get("last_accepted_by_owner")
    by_owner = dict(accepted_by_owner) if isinstance(accepted_by_owner, dict) else {}
    by_owner[owner_instance] = iso
    data["last_accepted_at"] = iso
    data["last_accepted_by_owner"] = by_owner
    try:
        _save_push_health(sources_path, data)
    except OSError:
        return


def recent_push_rejection(
    sources_path: Path,
    *,
    owner_instance: str | None = None,
) -> PushRejectionRecord | None:
    data = load_push_health(sources_path)
    rejected_at = _parse_utc(data.get("last_rejected_at"))
    if rejected_at is None:
        return None
    if owner_instance:
        accepted_by_owner = data.get("last_accepted_by_owner")
        if isinstance(accepted_by_owner, dict):
            accepted_at = _parse_utc(accepted_by_owner.get(owner_instance))
            if accepted_at is not None and accepted_at >= rejected_at:
                return None
    status_code = data.get("last_rejected_status")
    reason = data.get("last_rejected_reason")
    detail = data.get("last_rejected_detail")
    return PushRejectionRecord(
        rejected_at=rejected_at,
        status_code=status_code if isinstance(status_code, int) else 403,
        reason=reason if isinstance(reason, str) and reason else "source_not_allowed",
        detail=detail if isinstance(detail, str) and detail else "Federation push source not allowed",
    )


def push_receiver_sync_status(sources_path: Path) -> dict[str, Any]:
    data = load_push_health(sources_path)
    rejected_at = _parse_utc(data.get("last_rejected_at"))
    accepted_at = _parse_utc(data.get("last_accepted_at"))
    if rejected_at is not None and (accepted_at is None or rejected_at > accepted_at):
        sync_state = "rejected"
    elif accepted_at is not None:
        sync_state = "ok"
    else:
        sync_state = "absent"
    return {
        "sync_state": sync_state,
        "last_accepted_at": accepted_at,
        "last_rejected_at": rejected_at,
        "last_rejected_status": (
            data.get("last_rejected_status") if isinstance(data.get("last_rejected_status"), int) else None
        ),
        "last_rejected_reason": (
            data.get("last_rejected_reason") if isinstance(data.get("last_rejected_reason"), str) else None
        ),
        "last_rejected_detail": (
            data.get("last_rejected_detail") if isinstance(data.get("last_rejected_detail"), str) else None
        ),
        "rejection_count": data.get("rejection_count") if isinstance(data.get("rejection_count"), int) else 0,
    }
