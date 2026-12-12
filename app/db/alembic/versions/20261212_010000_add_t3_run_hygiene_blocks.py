from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261212_010000_add_t3_run_hygiene_blocks"
down_revision = "20261205_010000_add_t3_run_quality_metrics"
branch_labels = None
depends_on = None

_COLUMN = "hygiene_blocks"


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")
    inspector = sa.inspect(bind)
    if "t3_runs" not in set(inspector.get_table_names()):
        return
    existing = {column["name"] for column in inspector.get_columns("t3_runs")}
    if _COLUMN not in existing:
        with op.batch_alter_table("t3_runs") as batch_op:
            batch_op.add_column(sa.Column(_COLUMN, sa.Integer(), server_default=sa.text("0"), nullable=False))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")
    inspector = sa.inspect(bind)
    if "t3_runs" not in set(inspector.get_table_names()):
        return
    existing = {column["name"] for column in inspector.get_columns("t3_runs")}
    if _COLUMN in existing:
        with op.batch_alter_table("t3_runs") as batch_op:
            batch_op.drop_column(_COLUMN)
