"""evaluation datasets, runs and per-item results"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def _id():
    return sa.Column("id", pg.UUID(as_uuid=True), primary_key=True)


def _t(name, nullable=False):
    return sa.Column(name, sa.Text, nullable=nullable)


def _json(name, nullable=False):
    return sa.Column(name, pg.JSONB, nullable=nullable)


def _created():
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
    )


def _fk(name, target, **kw):
    return sa.Column(name, pg.UUID(as_uuid=True), sa.ForeignKey(target, **kw), nullable=False)


def upgrade() -> None:
    # 평가는 운영자 CLI(app_owner)만 돌린다. app_runtime 에는 권한을 주지 않는다.
    op.create_table(
        "eval_datasets",
        _id(),
        _t("name"),
        _t("scenario"),
        _t("version"),
        sa.Column("items_sha256", sa.CHAR(64), nullable=False),
        _json("items_json"),
        _created(),
    )
    op.create_index(
        "uq_eval_datasets_content", "eval_datasets", ["name", "items_sha256"], unique=True
    )
    op.create_table(
        "eval_runs",
        _id(),
        _fk("dataset_id", "eval_datasets.id"),
        _json("item_ids"),
        _json("config_json"),
        _t("purpose"),
        _t("llm_mode"),
        _t("provider"),
        _t("model"),
        sa.Column("repeat_count", sa.Integer, nullable=False),
        sa.Column("cache_read_bypassed", sa.Boolean, nullable=False),
        _json("metrics_json", True),
        _t("status"),
        _json("stop_report", True),
        _created(),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "status IN ('running','completed','paused_budget','failed','interrupted')",
            name="ck_eval_run_status",
        ),
    )
    op.create_table(
        "eval_run_items",
        _id(),
        _fk("eval_run_id", "eval_runs.id", ondelete="CASCADE"),
        _t("item_id"),
        sa.Column("repeat_idx", sa.Integer, nullable=False),
        _json("answer_json"),
        _t("auto_verdict"),
        _json("citation_report"),
        _t("human_verdict", True),
        _json("error_tags"),
        _created(),
        sa.CheckConstraint(
            "auto_verdict IN ('pass','fail','abstain','needs_human_review')",
            name="ck_eval_auto_verdict",
        ),
        sa.CheckConstraint("human_verdict IN ('pass','fail')", name="ck_eval_human_verdict"),
    )
    op.create_index(
        "uq_eval_run_items", "eval_run_items", ["eval_run_id", "item_id", "repeat_idx"], unique=True
    )


def downgrade() -> None:
    for name in ("eval_run_items", "eval_runs", "eval_datasets"):
        op.drop_table(name)
