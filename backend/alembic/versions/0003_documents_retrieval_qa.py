"""documents, retrieval index, citation units, sessions, qa"""

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql as pg

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

NOW = sa.text("now()")


def _id():
    return sa.Column("id", pg.UUID(as_uuid=True), primary_key=True)


def _fk(name, target, cascade=False, **kw):
    return sa.Column(
        name,
        pg.UUID(as_uuid=True),
        sa.ForeignKey(target, ondelete="CASCADE" if cascade else None),
        **{"nullable": False, **kw},
    )


def _ts(name="created_at", **kw):
    return sa.Column(name, sa.DateTime(timezone=True), **{"nullable": False, "server_default": NOW, **kw})


def _t(name, nullable=False):
    return sa.Column(name, sa.Text, nullable=nullable)


def _i(name):
    return sa.Column(name, sa.Integer, nullable=False)


def upgrade() -> None:
    op.create_table(
        "user_sessions",
        sa.Column("token_sha256", sa.CHAR(64), primary_key=True),
        _fk("user_id", "users.id", cascade=True),
        _ts("expires_at", server_default=None),
        _ts(),
    )
    op.create_table(
        "documents",
        _id(),
        _t("doc_key", True),
        _t("doc_type"),
        _t("title"),
        _t("source"),
        sa.Column("effective_date", sa.Date),
        _t("version"),
        sa.Column("phase", sa.Integer, nullable=False, server_default=sa.text("1")),
        sa.Column("is_public_corpus", sa.Boolean, nullable=False, server_default=sa.text("false")),
        _t("masked_text"),
        sa.Column("file_sha256", sa.CHAR(64), nullable=False),
        _fk("uploaded_by", "users.id", nullable=True),
        sa.Column("superseded_at", sa.DateTime(timezone=True)),
        _ts(),
        sa.CheckConstraint(
            "doc_type IN ('statute','contract','precedent','case_doc')", name="ck_documents_type"
        ),
        sa.CheckConstraint("phase IN (1, 2)", name="ck_documents_phase"),
        sa.CheckConstraint(
            "CASE WHEN is_public_corpus THEN doc_key IS NOT NULL AND uploaded_by IS NULL "
            "ELSE uploaded_by IS NOT NULL END",
            name="ck_documents_owner",
        ),
    )
    op.create_index(
        "uq_documents_current_key",
        "documents",
        ["doc_key"],
        unique=True,
        postgresql_where=sa.text("superseded_at IS NULL"),
    )
    op.create_index("ix_documents_uploaded_by", "documents", ["uploaded_by"])
    op.create_table(
        "document_chunks",
        _id(),
        _fk("document_id", "documents.id", cascade=True),
        _i("chunk_index"),
        _t("article_no", True),
        sa.Column("is_special_clause", sa.Boolean, nullable=False, server_default=sa.text("false")),
        sa.Column(
            "cross_references", pg.JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        _t("content"),
        sa.Column("kiwi_tokens_tsv", pg.TSVECTOR, nullable=False),
        _i("char_start"),
        _i("char_end"),
    )
    op.create_index("ix_chunks_document", "document_chunks", ["document_id"])
    op.create_index("ix_chunks_tsv", "document_chunks", ["kiwi_tokens_tsv"], postgresql_using="gin")
    op.create_table(
        "embedding_segments",
        _id(),
        _fk("chunk_id", "document_chunks.id", cascade=True),
        _i("segment_idx"),
        _t("content_with_prefix"),
        _i("token_count"),
        _t("model_name"),
        sa.Column("embedding", Vector(384), nullable=False),
        sa.CheckConstraint("token_count <= 512", name="ck_segments_tokens"),
    )
    op.create_index(
        "uq_segments_chunk_idx", "embedding_segments", ["chunk_id", "segment_idx"], unique=True
    )
    op.create_table(
        "citation_units",
        _id(),
        _fk("document_id", "documents.id", cascade=True),
        sa.Column("canonical_citation_id", sa.Text, nullable=False, unique=True),
        _t("article_no", True),
        _t("paragraph_no", True),
        _t("item_no", True),
        _t("content"),
        _i("char_start"),
        _i("char_end"),
        sa.Column("span_sha256", sa.CHAR(64), nullable=False),
    )
    op.create_index("ix_units_document", "citation_units", ["document_id"])
    op.create_table(
        "chunk_citation_units",
        _fk("chunk_id", "document_chunks.id", cascade=True, primary_key=True),
        _fk("citation_unit_id", "citation_units.id", cascade=True, primary_key=True),
    )
    op.create_index("ix_chunk_units_unit", "chunk_citation_units", ["citation_unit_id"])
    op.create_table(
        "qa_sessions",
        _id(),
        _fk("user_id", "users.id"),
        sa.Column(
            "selected_doc_ids", pg.JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        _ts(),
    )
    op.create_table(
        "qa_messages",
        _id(),
        _fk("session_id", "qa_sessions.id"),
        _t("query_masked"),
        sa.Column("abstained", sa.Boolean, nullable=False),
        _t("abstain_reason", True),
        _t("conclusion_polarity"),
        sa.Column("answer_segments", pg.JSONB, nullable=False),
        sa.Column("rejected_citations", pg.JSONB, nullable=False),
        _t("config_version"),
        _ts(),
    )
    op.create_index("ix_qa_messages_session", "qa_messages", ["session_id"])

    for statement in (
        "GRANT SELECT, INSERT, DELETE ON user_sessions TO app_runtime",
        "GRANT SELECT ON documents TO app_runtime",
        # is_public_corpus·doc_key·superseded_at 는 뺀다: API 서버는 공개 코퍼스를 만들거나 바꿀 수 없다.
        "GRANT INSERT (id, doc_type, title, source, version, masked_text, file_sha256, uploaded_by) "
        "ON documents TO app_runtime",
        "GRANT SELECT, INSERT ON document_chunks, embedding_segments, citation_units, "
        "chunk_citation_units, qa_sessions, qa_messages TO app_runtime",
    ):
        op.execute(statement)


def downgrade() -> None:
    for name in (
        "qa_messages",
        "qa_sessions",
        "chunk_citation_units",
        "citation_units",
        "embedding_segments",
        "document_chunks",
        "documents",
        "user_sessions",
    ):
        op.drop_table(name)
