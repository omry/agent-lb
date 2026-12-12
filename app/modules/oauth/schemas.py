from __future__ import annotations

from urllib.parse import urlsplit

from pydantic import Field, field_validator

from app.modules.shared.schemas import DashboardModel


class OauthStartRequest(DashboardModel):
    force_method: str | None = None
    provider: str | None = None
    callback_url: str | None = Field(default=None, max_length=2048)
    warmup_hours: float | None = Field(default=None, gt=0, le=168)
    warmup_capacity_percent: float | None = Field(default=None, gt=0, le=100)
    warmup_max_concurrent: int | None = Field(default=None, ge=1, le=32)
    expected_account_id: str | None = Field(default=None, min_length=1, max_length=200)

    @field_validator("callback_url")
    @classmethod
    def validate_callback_url(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        value = value.strip()
        parsed = urlsplit(value)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or "#" in value
            or any(char.isspace() or ord(char) < 32 for char in value)
        ):
            raise ValueError("Callback URL must be an HTTP(S) URL without credentials or a fragment.")
        _ = parsed.port
        return value


class OauthConfigResponse(DashboardModel):
    callback_url: str


class OauthStartResponse(DashboardModel):
    flow_id: str | None = None
    method: str
    authorization_url: str | None = None
    callback_url: str | None = None
    verification_url: str | None = None
    user_code: str | None = None
    device_auth_id: str | None = None
    interval_seconds: int | None = None
    expires_in_seconds: int | None = None
    expected_account_id: str | None = None


class OauthStatusResponse(DashboardModel):
    status: str
    error_message: str | None = None
    probe_status_code: int | None = Field(default=None, exclude_if=lambda value: value is None)


class OauthCompleteRequest(DashboardModel):
    flow_id: str | None = None
    device_auth_id: str | None = None
    user_code: str | None = None


class OauthCompleteResponse(DashboardModel):
    status: str


class ManualCallbackRequest(DashboardModel):
    callback_url: str
    flow_id: str | None = None


class ManualCallbackResponse(DashboardModel):
    status: str
    error_message: str | None = None
    probe_status_code: int | None = Field(default=None, exclude_if=lambda value: value is None)
