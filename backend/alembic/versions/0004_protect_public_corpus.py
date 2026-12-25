"""app_runtime cannot add chunks or citation units to the public corpus"""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

_PRIVATE_DOCUMENT = (
    "EXISTS (SELECT 1 FROM documents d WHERE d.id = document_id AND NOT d.is_public_corpus)"
)
# 아래 두 표의 하위 질의는 각 표의 SELECT 정책(전체 허용)을 거친다.
_PRIVATE_CHUNK = (
    "EXISTS (SELECT 1 FROM document_chunks c JOIN documents d ON d.id = c.document_id "
    "WHERE c.id = chunk_id AND NOT d.is_public_corpus)"
)
_SAME_DOCUMENT = (
    "EXISTS (SELECT 1 FROM document_chunks c JOIN documents d ON d.id = c.document_id "
    "JOIN citation_units u ON u.document_id = d.id "
    "WHERE c.id = chunk_id AND u.id = citation_unit_id AND NOT d.is_public_corpus)"
)
CHECKS = {
    "document_chunks": _PRIVATE_DOCUMENT,
    "citation_units": _PRIVATE_DOCUMENT,
    "embedding_segments": _PRIVATE_CHUNK,
    "chunk_citation_units": _SAME_DOCUMENT,
}


def upgrade() -> None:
    # 표의 주인인 app_owner(코퍼스 적재)는 정책의 적용을 받지 않는다.
    for table, check in CHECKS.items():
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY read_all ON {table} FOR SELECT TO app_runtime USING (true)")
        op.execute(
            f"CREATE POLICY add_private ON {table} FOR INSERT TO app_runtime WITH CHECK ({check})"
        )


def downgrade() -> None:
    for table in CHECKS:
        op.execute(f"DROP POLICY add_private ON {table}")
        op.execute(f"DROP POLICY read_all ON {table}")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
