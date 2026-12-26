"""prompt/search config versions, evaluations from the console, row security for its account"""

import json
from pathlib import Path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

_UUID = pg.UUID(as_uuid=True)
_TS = sa.DateTime(timezone=True)
_EVAL_EMAIL = "eval-runner@local.invalid"
_EVAL = "(SELECT eval_account_id())"
_DRAFT_INSERT = (
    "id, author_id, doc_type, attached_doc_ids, facts_masked, entity_binding_json, status, "
    "config_id"
)

# app_console 은 공개 자료와 평가용 계정의 행만 본다. 하위 질의에도 그 표의 정책이 걸린다.
_CHILDREN = {
    "document_chunks": (
        "document_id IN (SELECT id FROM documents)",
        "document_id IN (SELECT id FROM documents WHERE NOT is_public_corpus)",
    ),
    "citation_units": (
        "document_id IN (SELECT id FROM documents)",
        "document_id IN (SELECT id FROM documents WHERE NOT is_public_corpus)",
    ),
    "embedding_segments": (
        "chunk_id IN (SELECT id FROM document_chunks)",
        "chunk_id IN (SELECT c.id FROM document_chunks c JOIN documents d ON d.id = c.document_id "
        "WHERE NOT d.is_public_corpus)",
    ),
    "chunk_citation_units": (
        "chunk_id IN (SELECT id FROM document_chunks)",
        "EXISTS (SELECT 1 FROM document_chunks c JOIN documents d ON d.id = c.document_id "
        "JOIN citation_units u ON u.document_id = d.id "
        "WHERE c.id = chunk_id AND u.id = citation_unit_id AND NOT d.is_public_corpus)",
    ),
}
_GRANTS = (
    "SELECT ON prompt_search_configs TO app_runtime",
    "INSERT (config_id) ON draft_runs TO app_runtime",
    "EXECUTE ON FUNCTION eval_account_id() TO app_runtime, app_console",
    # 설정: 내용은 추가만 되고 운영 표시만 바뀐다.
    "SELECT, INSERT, UPDATE (is_active, activated_at) ON prompt_search_configs TO app_console",
    # 평가 기록: 삭제 권한은 없다. 장애로 답을 받지 못한 문항은 갱신한다.
    "INSERT ON eval_datasets, eval_runs, eval_run_items TO app_console",
    "UPDATE (status, stop_report, finished_at) ON eval_runs TO app_console",
    "UPDATE (answer_json, auto_verdict, citation_report, error_tags) ON eval_run_items "
    "TO app_console",
    # 예산: 행을 잠그고 중단·1회 허용량을 갱신한다. 상한은 바꿀 수 없다.
    "SELECT, UPDATE (hard_stop_locked, locked_reason, one_time_override_tokens, updated_at) "
    "ON budget_policies TO app_console",
    "SELECT, INSERT, UPDATE ON token_reservations TO app_console",
    "INSERT ON token_usage_ledger TO app_console",
    "SELECT, INSERT ON llm_response_cache TO app_console",
    # 평가용 문서와 초안
    "SELECT, DELETE, INSERT (id, doc_type, title, source, version, masked_text, file_sha256, "
    "uploaded_by) ON documents TO app_console",
    f"SELECT, INSERT ON {', '.join(_CHILDREN)} TO app_console",
    f"SELECT, DELETE, INSERT ({_DRAFT_INSERT}), UPDATE (status, resume_step, "
    "verified_content_sha256, final_draft_json, updated_at) ON draft_runs TO app_console",
    "SELECT, INSERT, DELETE ON draft_steps TO app_console",
)


def _policies() -> dict[str, list[str]]:
    """표마다 (정책 이름, 나머지 정의)."""
    drafts = "draft_run_id IN (SELECT id FROM draft_runs)"
    policies = {
        # app_runtime 은 지금처럼 쓰되, 평가용 계정의 행은 화면 목록에 섞이지 않게 숨긴다.
        "documents": [
            f"runtime_rows ON documents TO app_runtime "
            f"USING (uploaded_by IS DISTINCT FROM {_EVAL}) "
            f"WITH CHECK (uploaded_by IS DISTINCT FROM {_EVAL})",
            f"console_read ON documents FOR SELECT TO app_console "
            f"USING (is_public_corpus OR uploaded_by = {_EVAL})",
            f"console_add ON documents FOR INSERT TO app_console "
            f"WITH CHECK (NOT is_public_corpus AND uploaded_by = {_EVAL})",
            f"console_delete ON documents FOR DELETE TO app_console "
            f"USING (NOT is_public_corpus AND uploaded_by = {_EVAL})",
        ],
        "draft_runs": [
            f"runtime_rows ON draft_runs TO app_runtime "
            f"USING (author_id IS DISTINCT FROM {_EVAL}) "
            f"WITH CHECK (author_id IS DISTINCT FROM {_EVAL})",
            f"console_rows ON draft_runs TO app_console "
            f"USING (author_id = {_EVAL}) WITH CHECK (author_id = {_EVAL})",
        ],
        "draft_steps": [
            f"{who}_rows ON draft_steps TO app_{who} USING ({drafts}) WITH CHECK ({drafts})"
            for who in ("runtime", "console")
        ],
    }
    for table, (readable, own) in _CHILDREN.items():
        policies[table] = [
            f"console_read ON {table} FOR SELECT TO app_console USING ({readable})",
            f"console_add ON {table} FOR INSERT TO app_console WITH CHECK ({own})",
        ]
    return policies


def upgrade() -> None:
    op.create_table(
        "prompt_search_configs",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("version_tag", sa.Text, nullable=False, unique=True),
        sa.Column("note", sa.Text, nullable=False),
        sa.Column("prompts_json", pg.JSONB, nullable=False),
        sa.Column("search_params_json", pg.JSONB, nullable=False),
        sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.text("false")),
        sa.Column("activated_at", _TS),
        sa.Column("created_by", _UUID, sa.ForeignKey("users.id")),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "NOT is_active OR activated_at IS NOT NULL", name="ck_config_activated"
        ),
    )
    op.create_index(
        "uq_config_active",
        "prompt_search_configs",
        ["is_active"],
        unique=True,
        postgresql_where=sa.text("is_active"),
    )
    # 지금까지 코드와 YAML 에 있던 값. 이 파일은 마이그레이션과 함께 고정한다.
    first = json.loads(Path(__file__).with_name("0009_first_config.json").read_text("utf-8"))
    op.get_bind().execute(
        sa.text(
            "INSERT INTO prompt_search_configs (id, version_tag, note, prompts_json, "
            "search_params_json, is_active, activated_at) VALUES (gen_random_uuid(), 'v1', "
            "'처음 값', CAST(:prompts AS jsonb), CAST(:search AS jsonb), true, now())"
        ),
        {"prompts": json.dumps(first["prompts"]), "search": json.dumps(first["search"])},
    )
    for table in ("eval_runs", "draft_runs"):
        op.add_column(
            table, sa.Column("config_id", _UUID, sa.ForeignKey("prompt_search_configs.id"))
        )
    op.add_column("eval_runs", sa.Column("triggered_by", _UUID, sa.ForeignKey("users.id")))

    # 평가용 계정: 비활성이고 비밀번호가 없어 로그인할 수 없다. 이미 있으면 그대로 쓴다.
    op.get_bind().execute(
        sa.text(
            "INSERT INTO users (id, email, name, role, password_hash, is_active) VALUES "
            "(gen_random_uuid(), :email, '평가 실행기', 'practitioner', '!', false) "
            "ON CONFLICT (email) DO NOTHING"
        ),
        {"email": _EVAL_EMAIL},
    )
    # 이메일을 읽을 권한이 없는 계정도 정책에서 쓸 수 있게 주인 권한으로 id 만 돌려준다.
    op.execute(
        "CREATE FUNCTION eval_account_id() RETURNS uuid LANGUAGE sql STABLE SECURITY DEFINER "
        f"SET search_path = public, pg_temp AS $$ SELECT id FROM users WHERE email = '{_EVAL_EMAIL}' $$"
    )
    op.execute("REVOKE ALL ON FUNCTION eval_account_id() FROM PUBLIC")
    for grant in _GRANTS:
        op.execute(f"GRANT {grant}")
    for table, policies in _policies().items():
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")  # 딸린 표는 이미 켜져 있다
        for policy in policies:
            op.execute(f"CREATE POLICY {policy}")


def downgrade() -> None:
    for table, policies in _policies().items():
        for policy in policies:
            op.execute(f"DROP POLICY {policy.split()[0]} ON {table}")
        if table not in _CHILDREN:
            op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
    for grant in _GRANTS:
        if "prompt_search_configs" not in grant and "FUNCTION" not in grant:
            op.execute("REVOKE " + grant.replace(" TO app_", " FROM app_"))
    op.drop_column("eval_runs", "triggered_by")
    for table in ("draft_runs", "eval_runs"):
        op.drop_column(table, "config_id")
    op.execute("DROP FUNCTION eval_account_id()")
    op.drop_table("prompt_search_configs")
