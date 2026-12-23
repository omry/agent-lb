from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, Index, Integer, String, Text, false, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class T3Thread(Base):
    __tablename__ = "t3_threads"
    __table_args__ = (Index("ix_t3_threads_root", "host", "root_thread_id"),)

    host: Mapped[str] = mapped_column(String(32), primary_key=True)
    thread_id: Mapped[str] = mapped_column(Text, primary_key=True)
    environment_id: Mapped[str | None] = mapped_column(String(96), nullable=True)
    project_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    project_title: Mapped[str | None] = mapped_column(Text, nullable=True)
    workspace_root: Mapped[str | None] = mapped_column(Text, nullable=True)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    provider_instance: Mapped[str | None] = mapped_column(String(64), nullable=True)
    model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    parent_thread_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    root_thread_id: Mapped[str] = mapped_column(Text, nullable=False)
    relationship: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(16), nullable=True)
    creation_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class T3NativeSession(Base):
    __tablename__ = "t3_native_sessions"
    __table_args__ = (Index("ix_t3_native_sessions_thread", "host", "thread_id"),)

    native_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    host: Mapped[str] = mapped_column(String(32), nullable=False)
    thread_id: Mapped[str] = mapped_column(Text, nullable=False)
    driver: Mapped[str] = mapped_column(String(32), nullable=False)
    provider_instance: Mapped[str | None] = mapped_column(String(64), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class T3Run(Base):
    __tablename__ = "t3_runs"
    __table_args__ = (
        Index("ix_t3_runs_completed", "host", "completed_at"),
        Index("ix_t3_runs_thread", "host", "thread_id"),
    )

    host: Mapped[str] = mapped_column(String(32), primary_key=True)
    run_id: Mapped[str] = mapped_column(Text, primary_key=True)
    thread_id: Mapped[str] = mapped_column(Text, nullable=False)
    ordinal: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)
    provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    provider_instance: Mapped[str | None] = mapped_column(String(64), nullable=True)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    effort: Mapped[str | None] = mapped_column(String(32), nullable=True)
    options_json: Mapped[list[dict] | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    stop_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_quota_fallback: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    task_class: Mapped[str | None] = mapped_column(String(64), nullable=True)
    verification_checks: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)
    verification_passed: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)
    hard_floor_hits: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)
    hygiene_blocks: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)
    input_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cached_input_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cache_creation_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    reasoning_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    turn_token_usage_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    requested_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
