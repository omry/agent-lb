from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261205_010000_add_t3_run_quality_metrics"
down_revision = "20261204_010000_add_routing_telemetry_seam"
branch_labels = None
depends_on = None

_COLUMNS = ("verification_checks", "verification_passed", "hard_floor_hits")


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")
    inspector = sa.inspect(bind)
    if "t3_runs" not in set(inspector.get_table_names()):
        return
    existing = {column["name"] for column in inspector.get_columns("t3_runs")}
    missing = [col for col in _COLUMNS if col not in existing]
    if missing:
        with op.batch_alter_table("t3_runs") as batch_op:
            for col in missing:
                batch_op.add_column(sa.Column(col, sa.Integer(), server_default=sa.text("0"), nullable=False))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")
    inspector = sa.inspect(bind)
    if "t3_runs" not in set(inspector.get_table_names()):
        return
    existing = {column["name"] for column in inspector.get_columns("t3_runs")}
    present = [col for col in reversed(_COLUMNS) if col in existing]
    if present:
        with op.batch_alter_table("t3_runs") as batch_op:
            for col in present:
                batch_op.drop_column(col)
