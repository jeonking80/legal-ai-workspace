"""administrator console: pii rule versions, roles, budget limits, audit reading"""

import json
from pathlib import Path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None

_UUID = pg.UUID(as_uuid=True)
_GRANTS = (
    # 역할 변경. 비밀번호 해시와 세션 해시는 읽지 못한다.
    "SELECT (email, role, is_active, created_at), UPDATE (role) ON users TO app_console",
    "SELECT (user_id), DELETE ON user_sessions TO app_console",
    "EXECUTE ON FUNCTION release_reviews(uuid) TO app_console",
    # 0009 는 중단·1회 허용량만 열었다. 시연 구간은 명령줄에서만 바꾼다.
    "UPDATE (max_tokens, max_cost_usd, calibration_status, override_granted_at, updated_by) "
    "ON budget_policies TO app_console",
    "SELECT (event_type, actor_id, actor_role, target_type, target_id, detail_json, created_at) "
    "ON audit_logs TO app_console",
)


def upgrade() -> None:
    op.create_table(
        "pii_rule_versions",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("version_tag", sa.Text, nullable=False, unique=True),
        sa.Column("note", sa.Text, nullable=False),
        sa.Column("allow_patterns", pg.JSONB, nullable=False),
        sa.Column("not_person", pg.JSONB, nullable=False),
        sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.text("false")),
        sa.Column("created_by", _UUID, sa.ForeignKey("users.id")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index(
        "uq_pii_rules_active",
        "pii_rule_versions",
        ["is_active"],
        unique=True,
        postgresql_where=sa.text("is_active"),
    )
    # 지금까지 config/pii_rules.yaml 에 있던 값. 이 파일은 마이그레이션과 함께 고정한다.
    first = json.loads(Path(__file__).with_name("0010_first_pii_rules.json").read_text("utf-8"))
    op.get_bind().execute(
        sa.text(
            "INSERT INTO pii_rule_versions (id, version_tag, note, allow_patterns, not_person, "
            "is_active) VALUES (gen_random_uuid(), 'v1', '처음 값', CAST(:patterns AS jsonb), "
            "CAST(:words AS jsonb), true)"
        ),
        {
            "patterns": json.dumps(first["allow_patterns"]),
            "words": json.dumps(first["not_person"]),
        },
    )
    op.execute("GRANT SELECT ON pii_rule_versions TO app_runtime")
    op.execute("GRANT SELECT, INSERT, UPDATE (is_active) ON pii_rule_versions TO app_console")

    # app_console 은 사용자의 초안을 볼 수 없다. 검토자가 아닌 사용자에게 남은 배정만
    # 주인 권한으로 풀어, 이 함수로 다른 검토자의 배정을 건드리지 못하게 한다.
    # 반려된 초안을 다시 내는 중이면 아직 반려로 보인다. 먼저 모두 잠가 끝난 뒤의 상태를 본다.
    op.execute(
        "CREATE FUNCTION release_reviews(target uuid) RETURNS SETOF uuid LANGUAGE sql VOLATILE "
        "SECURITY DEFINER SET search_path = public, pg_temp AS $$ "
        "SELECT 1 FROM draft_runs WHERE reviewer_id = target ORDER BY id FOR UPDATE; "
        "UPDATE draft_runs SET reviewer_id = NULL, updated_at = now() "
        "WHERE reviewer_id = target AND status NOT IN ('APPROVED', 'REJECTED') "
        "AND NOT EXISTS (SELECT 1 FROM users WHERE id = target AND role = 'reviewer') "
        "RETURNING id $$"
    )
    op.execute("REVOKE ALL ON FUNCTION release_reviews(uuid) FROM PUBLIC")
    for grant in _GRANTS:
        op.execute(f"GRANT {grant}")


def downgrade() -> None:
    for grant in _GRANTS:
        op.execute("REVOKE " + grant.replace(" TO app_", " FROM app_"))
    op.execute("DROP FUNCTION release_reviews(uuid)")
    op.drop_table("pii_rule_versions")
