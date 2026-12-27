"""work time per task and manual baselines"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

_UUID = pg.UUID(as_uuid=True)
_TS = sa.DateTime(timezone=True)
_TYPES = "task_type IN ('qa','draft_notice','draft_opinion')"
_GRANTS = (
    "SELECT, INSERT, UPDATE (completed_at, quality_passed) ON work_tasks TO app_runtime",
    "SELECT, INSERT, UPDATE (active_seconds) ON work_time_logs TO app_runtime",
    "SELECT ON work_tasks, work_time_logs TO app_console",
    "SELECT, INSERT, UPDATE (voided_at) ON roi_baselines TO app_console",
)


def upgrade() -> None:
    op.create_table(
        "work_tasks",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("task_type", sa.Text, nullable=False),
        sa.Column("user_id", _UUID, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("started_at", _TS, nullable=False),
        sa.Column("completed_at", _TS),
        sa.Column("quality_passed", sa.Boolean),
        sa.CheckConstraint(_TYPES, name="ck_work_task_type"),
        sa.CheckConstraint(
            "(completed_at IS NULL) = (quality_passed IS NULL) AND completed_at >= started_at",
            name="ck_work_task_completed",
        ),
    )
    op.create_index("ix_work_tasks_started", "work_tasks", ["started_at"])
    op.create_table(
        "work_time_logs",
        sa.Column("task_id", _UUID, sa.ForeignKey("work_tasks.id"), primary_key=True),
        sa.Column("user_id", _UUID, sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("active_seconds", sa.Integer, nullable=False),
        sa.CheckConstraint("active_seconds >= 0", name="ck_work_time_active"),
    )
    op.create_table(
        "roi_baselines",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("task_type", sa.Text, nullable=False),
        sa.Column("seconds", sa.Integer, nullable=False),
        sa.Column("note", sa.Text, nullable=False),
        sa.Column("created_by", _UUID, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.func.now()),
        sa.Column("voided_at", _TS),
        sa.CheckConstraint(_TYPES, name="ck_baseline_task_type"),
        sa.CheckConstraint("seconds > 0", name="ck_baseline_seconds"),
    )
    for grant in _GRANTS:
        op.execute(f"GRANT {grant}")


def downgrade() -> None:
    for table in ("roi_baselines", "work_time_logs", "work_tasks"):
        op.drop_table(table)
