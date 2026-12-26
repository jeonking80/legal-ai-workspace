"""evaluation console account, human error tags, dataset reviews"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if not op.get_bind().scalar(
        sa.text("SELECT count(*) FROM pg_roles WHERE rolname = 'app_console'")
    ):
        raise RuntimeError(
            "app_console 계정이 없습니다. backend/README.md 의 '계정 추가'를 먼저 실행하세요"
        )
    op.add_column(
        "eval_run_items",
        sa.Column("human_tags", pg.JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
    )
    op.create_table(
        "eval_dataset_reviews",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("dataset_name", sa.Text, nullable=False),
        sa.Column("item_id", sa.Text, nullable=False),
        sa.Column("item_sha256", sa.CHAR(64), nullable=False),
        sa.Column("correct", sa.Boolean, nullable=False),
        sa.Column("note", sa.Text, nullable=False),
        sa.Column("reviewer_id", pg.UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("correct OR note <> ''", name="ck_eval_review_note"),
    )
    op.create_index("ix_eval_reviews_item", "eval_dataset_reviews", ["item_sha256", "id"])
    # 화면의 평가 기능만 쓰는 계정. 실행·예산·역할 권한은 그 기능을 만드는 단계에서 준다.
    for statement in (
        "GRANT SELECT (id, name) ON users TO app_console",
        "GRANT SELECT ON eval_datasets, eval_runs, eval_run_items, token_usage_ledger "
        "TO app_console",
        "GRANT UPDATE (metrics_json) ON eval_runs TO app_console",
        "GRANT UPDATE (human_verdict, human_tags, rubric_scores) ON eval_run_items TO app_console",
        "GRANT SELECT, INSERT ON eval_dataset_reviews TO app_console",
        "GRANT USAGE ON SEQUENCE eval_dataset_reviews_id_seq TO app_console",
        "GRANT SELECT (id), INSERT ON audit_logs TO app_console",
        "GRANT USAGE ON SEQUENCE audit_logs_id_seq TO app_console",
    ):
        op.execute(statement)


def downgrade() -> None:
    op.execute(
        "REVOKE ALL ON users, eval_datasets, eval_runs, eval_run_items, token_usage_ledger, "
        "audit_logs FROM app_console"
    )
    op.execute("REVOKE ALL ON SEQUENCE audit_logs_id_seq FROM app_console")
    op.drop_table("eval_dataset_reviews")
    op.drop_column("eval_run_items", "human_tags")
