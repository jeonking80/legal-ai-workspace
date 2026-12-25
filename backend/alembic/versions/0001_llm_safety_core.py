"""llm safety core"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "audit_logs",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("actor_id", sa.UUID(), nullable=True),
        sa.Column("actor_role", sa.Text(), nullable=False),
        sa.Column("target_type", sa.Text(), nullable=True),
        sa.Column("target_id", sa.Text(), nullable=True),
        sa.Column(
            "detail_json",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_audit_created_at", "audit_logs", ["created_at"], unique=False)
    op.create_table(
        "budget_policies",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("max_tokens", sa.BigInteger(), nullable=True),
        sa.Column("max_cost_usd", sa.Numeric(precision=16, scale=8), nullable=True),
        sa.Column(
            "one_time_override_tokens", sa.BigInteger(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "hard_stop_locked", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("locked_reason", sa.Text(), nullable=True),
        sa.Column(
            "calibration_status", sa.Text(), server_default=sa.text("'pending'"), nullable=False
        ),
        sa.Column("updated_by", sa.Text(), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "calibration_status IN ('pending','calibrated')", name="ck_budget_calibration"
        ),
        sa.CheckConstraint(
            "scope IN ('request','demo_temp','qa_single','draft_agent','eval_run','daily','monthly')",
            name="ck_budget_scope",
        ),
        sa.CheckConstraint("max_cost_usd > 0", name="ck_budget_max_cost"),
        sa.CheckConstraint("max_tokens > 0", name="ck_budget_max_tokens"),
        sa.CheckConstraint("one_time_override_tokens >= 0", name="ck_budget_override"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("scope"),
    )
    op.create_table(
        "llm_response_cache",
        sa.Column("cache_key", sa.CHAR(length=64), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("response_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("input_tokens", sa.BigInteger(), nullable=False),
        sa.Column("output_tokens", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("cache_key"),
    )
    op.create_table(
        "users",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("role IN ('practitioner','reviewer','admin')", name="ck_users_role"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("email"),
    )
    op.create_table(
        "token_reservations",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("policy_scope", sa.Text(), nullable=False),
        sa.Column("task_id", sa.Text(), nullable=False),
        sa.Column("purpose", sa.Text(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("reserved_input_tokens", sa.BigInteger(), nullable=False),
        sa.Column("reserved_output_tokens", sa.BigInteger(), nullable=False),
        sa.Column("reserved_cost_usd", sa.Numeric(precision=16, scale=8), nullable=False),
        sa.Column("fallback_used", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=True),
        sa.Column("status", sa.Text(), server_default=sa.text("'reserved'"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('reserved','settled','released','timeout_estimated','expired_estimated')",
            name="ck_reservation_status",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_reservations_open",
        "token_reservations",
        ["created_at"],
        unique=False,
        postgresql_where=sa.text("status = 'reserved'"),
    )
    op.create_table(
        "token_usage_ledger",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("reservation_id", sa.UUID(), nullable=True),
        sa.Column("task_id", sa.Text(), nullable=False),
        sa.Column("purpose", sa.Text(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("input_tokens", sa.BigInteger(), nullable=False),
        sa.Column("output_tokens", sa.BigInteger(), nullable=False),
        sa.Column("estimated_cost_usd", sa.Numeric(precision=16, scale=8), nullable=False),
        sa.Column("record_status", sa.Text(), nullable=False),
        sa.Column("cache_hit", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("fallback_used", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "record_status IN ('actual','timeout_estimated','expired_estimated')",
            name="ck_ledger_status",
        ),
        sa.CheckConstraint("input_tokens >= 0 AND output_tokens >= 0", name="ck_ledger_tokens"),
        sa.ForeignKeyConstraint(
            ["reservation_id"],
            ["token_reservations.id"],
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("reservation_id"),
    )
    op.create_index("ix_ledger_created_at", "token_usage_ledger", ["created_at"], unique=False)
    op.create_index("ix_ledger_task_id", "token_usage_ledger", ["task_id"], unique=False)

    # app_runtime(API 서버) 최소 권한.
    # - 원장·감사 로그: 추가 전용
    # - 예산 정책: 상한·보정 상태는 바꿀 수 없고 잠금·override 차감만 가능
    for statement in (
        "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM app_runtime",
        "GRANT SELECT ON users TO app_runtime",
        "GRANT SELECT ON budget_policies TO app_runtime",
        "GRANT UPDATE (hard_stop_locked, locked_reason, one_time_override_tokens, updated_at) "
        "ON budget_policies TO app_runtime",
        "GRANT SELECT, INSERT, UPDATE ON token_reservations TO app_runtime",
        "GRANT SELECT, INSERT ON token_usage_ledger TO app_runtime",
        "GRANT SELECT, INSERT ON llm_response_cache TO app_runtime",
        "GRANT SELECT, INSERT ON audit_logs TO app_runtime",
        "GRANT USAGE ON SEQUENCE audit_logs_id_seq TO app_runtime",
    ):
        op.execute(statement)


def downgrade() -> None:
    op.drop_index("ix_ledger_task_id", table_name="token_usage_ledger")
    op.drop_index("ix_ledger_created_at", table_name="token_usage_ledger")
    op.drop_table("token_usage_ledger")
    op.drop_index(
        "ix_reservations_open",
        table_name="token_reservations",
        postgresql_where=sa.text("status = 'reserved'"),
    )
    op.drop_table("token_reservations")
    op.drop_table("users")
    op.drop_table("llm_response_cache")
    op.drop_table("budget_policies")
    op.drop_index("ix_audit_created_at", table_name="audit_logs")
    op.drop_table("audit_logs")
