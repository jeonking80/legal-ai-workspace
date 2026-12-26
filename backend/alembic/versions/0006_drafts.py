"""draft runs and step snapshots; approved drafts are immutable"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

_UUID = pg.UUID(as_uuid=True)
_TS = sa.DateTime(timezone=True)


def _now(name):
    return sa.Column(name, _TS, nullable=False, server_default=sa.text("now()"))


def upgrade() -> None:
    op.create_table(
        "draft_runs",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("author_id", _UUID, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("doc_type", sa.Text, nullable=False),
        sa.Column("attached_doc_ids", pg.JSONB, nullable=False),
        sa.Column("facts_masked", sa.Text, nullable=False),
        sa.Column("entity_binding_json", pg.JSONB, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("resume_step", sa.Text),
        sa.Column("verified_content_sha256", sa.CHAR(64)),
        sa.Column("reviewer_id", _UUID, sa.ForeignKey("users.id")),
        sa.Column("reviewer_feedback_masked", sa.Text),
        sa.Column("final_draft_json", pg.JSONB),
        sa.Column("approved_at", _TS),
        _now("created_at"),
        _now("updated_at"),
        sa.CheckConstraint("doc_type IN ('notice','review_opinion')", name="ck_draft_doc_type"),
        sa.CheckConstraint(
            "status IN ('FACT_STRUCTURING','RETRIEVAL','ISSUE_CHECKLIST','DRAFT_GENERATION',"
            "'INDEPENDENT_VERIFICATION','PENDING_REVIEWER_APPROVAL','APPROVED','REJECTED',"
            "'USER_EDITING','PAUSED_BUDGET','FAILED')",
            name="ck_draft_status",
        ),
        sa.CheckConstraint(
            "(status IN ('PAUSED_BUDGET','FAILED')) = (resume_step IS NOT NULL) AND "
            "(resume_step IS NULL OR resume_step IN ('FACT_STRUCTURING','RETRIEVAL',"
            "'ISSUE_CHECKLIST','DRAFT_GENERATION','INDEPENDENT_VERIFICATION'))",
            name="ck_draft_resume",
        ),
        sa.CheckConstraint("reviewer_id <> author_id", name="ck_draft_self_review"),
        sa.CheckConstraint(
            "(status = 'APPROVED') = (approved_at IS NOT NULL) AND (status <> 'APPROVED' OR "
            "(reviewer_id IS NOT NULL AND final_draft_json IS NOT NULL "
            "AND verified_content_sha256 IS NOT NULL))",
            name="ck_draft_approved",
        ),
    )
    op.create_index("ix_draft_runs_author", "draft_runs", ["author_id"])
    op.create_index("ix_draft_runs_reviewer", "draft_runs", ["reviewer_id"])
    op.create_table(
        "draft_steps",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("draft_run_id", _UUID, sa.ForeignKey("draft_runs.id"), nullable=False),
        sa.Column("step_name", sa.Text, nullable=False),
        sa.Column("attempt_no", sa.Integer, nullable=False),
        sa.Column("input_snapshot", pg.JSONB, nullable=False),
        sa.Column("output_snapshot", pg.JSONB, nullable=False),
        sa.Column("citation_report", pg.JSONB),
        _now("created_at"),
    )
    op.create_index(
        "uq_draft_steps", "draft_steps", ["draft_run_id", "step_name", "attempt_no"], unique=True
    )
    # 작성자·사실관계·매칭은 만든 뒤 바꿀 수 없고, 단계 기록은 추가만 된다.
    # 새 초안은 승인 관련 열을 쓸 수 없어 승인된 상태로 만들어 넣지 못한다.
    op.execute("GRANT SELECT, INSERT ON draft_steps TO app_runtime")
    op.execute("GRANT SELECT ON draft_runs TO app_runtime")
    op.execute(
        "GRANT INSERT (id, author_id, doc_type, attached_doc_ids, facts_masked, "
        "entity_binding_json, status) ON draft_runs TO app_runtime"
    )
    op.execute(
        "GRANT UPDATE (status, resume_step, verified_content_sha256, reviewer_id, "
        "reviewer_feedback_masked, final_draft_json, approved_at, updated_at) "
        "ON draft_runs TO app_runtime"
    )
    op.execute(
        "CREATE FUNCTION forbid_approved_draft_change() RETURNS trigger LANGUAGE plpgsql AS "
        "$$ BEGIN RAISE EXCEPTION 'approved draft is immutable'; END $$"
    )
    op.execute(
        "CREATE TRIGGER draft_runs_approved_immutable BEFORE UPDATE ON draft_runs "
        "FOR EACH ROW WHEN (OLD.status = 'APPROVED') "
        "EXECUTE FUNCTION forbid_approved_draft_change()"
    )


def downgrade() -> None:
    op.drop_table("draft_steps")
    op.drop_table("draft_runs")
    op.execute("DROP FUNCTION forbid_approved_draft_change()")
