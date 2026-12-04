from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261204_010000_add_routing_telemetry_seam"
down_revision = "20261128_030000_add_request_log_response_observability"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")
    inspector = sa.inspect(bind)
    request_columns = {column["name"] for column in inspector.get_columns("request_logs")}
    if "task_class" not in request_columns:
        with op.batch_alter_table("request_logs") as batch_op:
            batch_op.add_column(sa.Column("task_class", sa.String(length=64), nullable=True))

    tables = set(inspector.get_table_names())
    if "t3_runs" not in tables:
        op.create_table(
            "t3_runs",
            sa.Column("host", sa.String(length=32), nullable=False),
            sa.Column("run_id", sa.Text(), nullable=False),
            sa.Column("thread_id", sa.Text(), nullable=False),
            sa.Column("ordinal", sa.Integer(), server_default=sa.text("0"), nullable=False),
            sa.Column("provider", sa.String(length=64), nullable=True),
            sa.Column("provider_instance", sa.String(length=64), nullable=True),
            sa.Column("model", sa.String(length=128), nullable=True),
            sa.Column("effort", sa.String(length=32), nullable=True),
            sa.Column("options_json", sa.JSON(), nullable=True),
            sa.Column("status", sa.String(length=32), nullable=False),
            sa.Column("stop_reason", sa.String(length=64), nullable=True),
            sa.Column("is_quota_fallback", sa.Boolean(), server_default=sa.false(), nullable=False),
            sa.Column("task_class", sa.String(length=64), nullable=True),
            sa.Column("input_tokens", sa.BigInteger(), nullable=True),
            sa.Column("cached_input_tokens", sa.BigInteger(), nullable=True),
            sa.Column("cache_creation_tokens", sa.BigInteger(), nullable=True),
            sa.Column("output_tokens", sa.BigInteger(), nullable=True),
            sa.Column("reasoning_tokens", sa.BigInteger(), nullable=True),
            sa.Column("turn_token_usage_json", sa.JSON(), nullable=True),
            sa.Column("requested_at", sa.DateTime(), nullable=True),
            sa.Column("started_at", sa.DateTime(), nullable=True),
            sa.Column("completed_at", sa.DateTime(), nullable=True),
            sa.Column("duration_ms", sa.Integer(), nullable=True),
            sa.Column("first_seen_at", sa.DateTime(), nullable=False),
            sa.Column("last_seen_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("host", "run_id"),
        )
        op.create_index("ix_t3_runs_completed", "t3_runs", ["host", "completed_at"])
        op.create_index("ix_t3_runs_thread", "t3_runs", ["host", "thread_id"])


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")
    inspector = sa.inspect(bind)
    if "t3_runs" in set(inspector.get_table_names()):
        op.drop_index("ix_t3_runs_thread", table_name="t3_runs")
        op.drop_index("ix_t3_runs_completed", table_name="t3_runs")
        op.drop_table("t3_runs")
    request_columns = {column["name"] for column in inspector.get_columns("request_logs")}
    if "task_class" in request_columns:
        with op.batch_alter_table("request_logs") as batch_op:
            batch_op.drop_column("task_class")
