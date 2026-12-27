from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    CHAR,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# 설계서의 NUMERIC(10,4) 는 $0.0001 미만 호출을 0 으로 반올림해 누적 비용이 과소 집계되므로
# 소수 8자리를 쓴다.
USD = Numeric(16, 8)

EMBEDDING_DIM = 384


class Base(DeclarativeBase):
    pass


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)


def _now() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now())


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("role IN ('practitioner','reviewer','admin')", name="ck_users_role"),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    email: Mapped[str] = mapped_column(Text, unique=True)
    name: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text)
    password_hash: Mapped[str] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    created_at: Mapped[datetime] = _now()


class BudgetPolicy(Base):
    __tablename__ = "budget_policies"
    __table_args__ = (
        CheckConstraint(
            "scope IN ('request','demo_temp','qa_single','draft_agent','eval_run',"
            "'daily','monthly')",
            name="ck_budget_scope",
        ),
        CheckConstraint(
            "calibration_status IN ('pending','calibrated')", name="ck_budget_calibration"
        ),
        CheckConstraint("max_tokens > 0", name="ck_budget_max_tokens"),
        CheckConstraint("max_cost_usd > 0", name="ck_budget_max_cost"),
        CheckConstraint("one_time_override_tokens >= 0", name="ck_budget_override"),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    scope: Mapped[str] = mapped_column(Text, unique=True)
    max_tokens: Mapped[int | None] = mapped_column(BigInteger)
    max_cost_usd: Mapped[Decimal | None] = mapped_column(USD)
    one_time_override_tokens: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    # 1회성 허용량은 부여한 기간(일/월, 시연 구간) 안에서만 유효하다. NULL 이면 무효.
    override_granted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # demo_temp 전용: 이 시각 이후의 시연·스모크만 누적한다. NULL 이면 전체 기간.
    window_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    hard_stop_locked: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    locked_reason: Mapped[str | None] = mapped_column(Text)
    calibration_status: Mapped[str] = mapped_column(Text, server_default=text("'pending'"))
    updated_by: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = _now()


class TokenReservation(Base):
    """호출 1회 = 예약 1행. purpose/provider/model 등은 고아 예약을 원장에 옮길 때 필요하다."""

    __tablename__ = "token_reservations"
    __table_args__ = (
        CheckConstraint(
            "status IN ('reserved','settled','released','timeout_estimated','expired_estimated')",
            name="ck_reservation_status",
        ),
        Index("ix_reservations_open", "created_at", postgresql_where=text("status = 'reserved'")),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    policy_scope: Mapped[str] = mapped_column(Text)
    task_id: Mapped[str] = mapped_column(Text)
    purpose: Mapped[str] = mapped_column(Text)
    provider: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    reserved_input_tokens: Mapped[int] = mapped_column(BigInteger)
    reserved_output_tokens: Mapped[int] = mapped_column(BigInteger)
    reserved_cost_usd: Mapped[Decimal] = mapped_column(USD)
    fallback_used: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    status: Mapped[str] = mapped_column(Text, server_default=text("'reserved'"))
    created_at: Mapped[datetime] = _now()
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TokenUsageLedger(Base):
    """추가 전용. app_runtime 에는 SELECT/INSERT 만 부여한다."""

    __tablename__ = "token_usage_ledger"
    __table_args__ = (
        CheckConstraint(
            "record_status IN ('actual','timeout_estimated','expired_estimated')",
            name="ck_ledger_status",
        ),
        CheckConstraint("input_tokens >= 0 AND output_tokens >= 0", name="ck_ledger_tokens"),
        Index("ix_ledger_created_at", "created_at"),
        Index("ix_ledger_task_id", "task_id"),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    # UNIQUE: 예약 1건이 원장에 두 번 계상되는 것을 DB 수준에서 막는다.
    reservation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("token_reservations.id"), unique=True
    )
    task_id: Mapped[str] = mapped_column(Text)
    purpose: Mapped[str] = mapped_column(Text)
    provider: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    input_tokens: Mapped[int] = mapped_column(BigInteger)
    output_tokens: Mapped[int] = mapped_column(BigInteger)
    estimated_cost_usd: Mapped[Decimal] = mapped_column(USD)
    record_status: Mapped[str] = mapped_column(Text)
    cache_hit: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    fallback_used: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = _now()


class LlmResponseCache(Base):
    __tablename__ = "llm_response_cache"
    cache_key: Mapped[str] = mapped_column(CHAR(64), primary_key=True)
    provider: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    response_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    input_tokens: Mapped[int] = mapped_column(BigInteger)
    output_tokens: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = _now()


class AuditLog(Base):
    """추가 전용. detail_json 에는 마스킹된 값만 넣는다."""

    __tablename__ = "audit_logs"
    __table_args__ = (Index("ix_audit_created_at", "created_at"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(Text)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    actor_role: Mapped[str] = mapped_column(Text)
    target_type: Mapped[str | None] = mapped_column(Text)
    target_id: Mapped[str | None] = mapped_column(Text)
    detail_json: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = _now()


class UserSession(Base):
    """로그인 세션. 쿠키 원문이 아니라 해시만 저장한다."""

    __tablename__ = "user_sessions"
    token_sha256: Mapped[str] = mapped_column(CHAR(64), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _now()


class Document(Base):
    """원본 텍스트·원본 파일명·문맥 힌트 컬럼을 두지 않는다. 비공개 문서는 마스킹본만 있다."""

    __tablename__ = "documents"
    __table_args__ = (
        CheckConstraint(
            "doc_type IN ('statute','contract','precedent','case_doc')", name="ck_documents_type"
        ),
        CheckConstraint("phase IN (1, 2)", name="ck_documents_phase"),
        # 공개 자료는 doc_key, 비공개 업로드는 소유자가 반드시 있다.
        CheckConstraint(
            "CASE WHEN is_public_corpus THEN doc_key IS NOT NULL AND uploaded_by IS NULL "
            "ELSE uploaded_by IS NOT NULL END",
            name="ck_documents_owner",
        ),
        Index(
            "uq_documents_current_key",
            "doc_key",
            unique=True,
            postgresql_where=text("superseded_at IS NULL"),
        ),
        Index("ix_documents_uploaded_by", "uploaded_by"),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    doc_key: Mapped[str | None] = mapped_column(Text)
    doc_type: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text)
    effective_date: Mapped[date | None] = mapped_column(Date)
    version: Mapped[str] = mapped_column(Text)
    phase: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    is_public_corpus: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    masked_text: Mapped[str] = mapped_column(Text)
    # 공개 자료는 원문 파일, 비공개 문서는 마스킹본의 해시(원본에서 나온 값을 남기지 않는다).
    file_sha256: Mapped[str] = mapped_column(CHAR(64))
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    # 새 시행본이 들어오면 옛 시행본은 검색에서만 빼고, 과거 답변의 근거로는 남긴다.
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _now()


class DocumentChunk(Base):
    __tablename__ = "document_chunks"
    __table_args__ = (
        Index("ix_chunks_document", "document_id"),
        Index("ix_chunks_tsv", "kiwi_tokens_tsv", postgresql_using="gin"),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    document_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"))
    chunk_index: Mapped[int] = mapped_column(Integer)
    article_no: Mapped[str | None] = mapped_column(Text)
    is_special_clause: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    cross_references: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    content: Mapped[str] = mapped_column(Text)
    kiwi_tokens_tsv: Mapped[Any] = mapped_column(TSVECTOR)
    char_start: Mapped[int] = mapped_column(Integer)
    char_end: Mapped[int] = mapped_column(Integer)


class EmbeddingSegment(Base):
    __tablename__ = "embedding_segments"
    __table_args__ = (
        CheckConstraint("token_count <= 512", name="ck_segments_tokens"),
        Index("uq_segments_chunk_idx", "chunk_id", "segment_idx", unique=True),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    chunk_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("document_chunks.id", ondelete="CASCADE")
    )
    segment_idx: Mapped[int] = mapped_column(Integer)
    content_with_prefix: Mapped[str] = mapped_column(Text)
    token_count: Mapped[int] = mapped_column(Integer)
    model_name: Mapped[str] = mapped_column(Text)
    embedding: Mapped[Any] = mapped_column(Vector(EMBEDDING_DIM))


class CitationUnitRow(Base):
    __tablename__ = "citation_units"
    __table_args__ = (Index("ix_units_document", "document_id"),)
    id: Mapped[uuid.UUID] = _uuid_pk()
    document_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"))
    canonical_citation_id: Mapped[str] = mapped_column(Text, unique=True)
    article_no: Mapped[str | None] = mapped_column(Text)
    paragraph_no: Mapped[str | None] = mapped_column(Text)
    item_no: Mapped[str | None] = mapped_column(Text)
    content: Mapped[str] = mapped_column(Text)
    char_start: Mapped[int] = mapped_column(Integer)
    char_end: Mapped[int] = mapped_column(Integer)
    span_sha256: Mapped[str] = mapped_column(CHAR(64))


class ChunkCitationUnit(Base):
    __tablename__ = "chunk_citation_units"
    __table_args__ = (Index("ix_chunk_units_unit", "citation_unit_id"),)
    chunk_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("document_chunks.id", ondelete="CASCADE"), primary_key=True
    )
    citation_unit_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("citation_units.id", ondelete="CASCADE"), primary_key=True
    )


class QaSession(Base):
    __tablename__ = "qa_sessions"
    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    selected_doc_ids: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    created_at: Mapped[datetime] = _now()


class QaMessage(Base):
    __tablename__ = "qa_messages"
    __table_args__ = (Index("ix_qa_messages_session", "session_id"),)
    id: Mapped[uuid.UUID] = _uuid_pk()
    session_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("qa_sessions.id"))
    query_masked: Mapped[str] = mapped_column(Text)
    abstained: Mapped[bool] = mapped_column(Boolean)
    abstain_reason: Mapped[str | None] = mapped_column(Text)
    conclusion_polarity: Mapped[str] = mapped_column(Text)
    answer_segments: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    rejected_citations: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    config_version: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = _now()


class PromptSearchConfig(Base):
    """지시문의 업무 규칙과 검색 수치 한 벌. 저장한 내용은 고치지 않고 새 버전만 만든다."""

    __tablename__ = "prompt_search_configs"
    __table_args__ = (
        CheckConstraint("NOT is_active OR activated_at IS NOT NULL", name="ck_config_activated"),
        Index("uq_config_active", "is_active", unique=True, postgresql_where=text("is_active")),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    version_tag: Mapped[str] = mapped_column(Text, unique=True)
    note: Mapped[str] = mapped_column(Text)
    prompts_json: Mapped[dict[str, dict[str, str]]] = mapped_column(JSONB)
    search_params_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    # 처음 운영한 때. 값이 있으면 평가 없이 되돌릴 수 있다.
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = _now()


class PiiRuleVersion(Base):
    """개인정보 탐지의 예외 규칙. 저장한 내용은 고치지 않고 새 버전만 만든다."""

    __tablename__ = "pii_rule_versions"
    __table_args__ = (
        Index("uq_pii_rules_active", "is_active", unique=True, postgresql_where=text("is_active")),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    version_tag: Mapped[str] = mapped_column(Text, unique=True)
    note: Mapped[str] = mapped_column(Text)
    allow_patterns: Mapped[list[str]] = mapped_column(JSONB)
    not_person: Mapped[list[str]] = mapped_column(JSONB)
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = _now()


class EvalDataset(Base):
    """실행한 평가셋의 사본. 파일이 나중에 바뀌어도 무엇으로 채점했는지 남는다."""

    __tablename__ = "eval_datasets"
    __table_args__ = (Index("uq_eval_datasets_content", "name", "items_sha256", unique=True),)
    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(Text)
    scenario: Mapped[str] = mapped_column(Text)
    version: Mapped[str] = mapped_column(Text)
    items_sha256: Mapped[str] = mapped_column(CHAR(64))
    items_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = _now()


class EvalRun(Base):
    __tablename__ = "eval_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('running','completed','paused_budget','failed','interrupted')",
            name="ck_eval_run_status",
        ),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    dataset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("eval_datasets.id"))
    item_ids: Mapped[list[str]] = mapped_column(JSONB)
    config_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    # NULL: 설정 버전이 생기기 전의 실행
    config_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("prompt_search_configs.id"))
    # NULL: 운영자가 명령줄에서 시작함
    triggered_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    purpose: Mapped[str] = mapped_column(Text)
    llm_mode: Mapped[str] = mapped_column(Text)
    provider: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    repeat_count: Mapped[int] = mapped_column(Integer)
    cache_read_bypassed: Mapped[bool] = mapped_column(Boolean)
    metrics_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(Text)
    # 중단 보고: 소비량·초과 항목·중단 지점
    stop_report: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    created_at: Mapped[datetime] = _now()
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EvalRunItem(Base):
    __tablename__ = "eval_run_items"
    __table_args__ = (
        CheckConstraint(
            "auto_verdict IN ('pass','fail','abstain','needs_human_review')",
            name="ck_eval_auto_verdict",
        ),
        CheckConstraint("human_verdict IN ('pass','fail')", name="ck_eval_human_verdict"),
        Index("uq_eval_run_items", "eval_run_id", "item_id", "repeat_idx", unique=True),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    eval_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("eval_runs.id", ondelete="CASCADE"))
    item_id: Mapped[str] = mapped_column(Text)
    repeat_idx: Mapped[int] = mapped_column(Integer)
    answer_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    auto_verdict: Mapped[str] = mapped_column(Text)
    citation_report: Mapped[dict[str, Any]] = mapped_column(JSONB)
    human_verdict: Mapped[str | None] = mapped_column(Text)
    error_tags: Mapped[list[str]] = mapped_column(JSONB)
    # 사람이 붙인 오류 분류. 자동 태그(error_tags)와 섞지 않는다.
    human_tags: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    # 시나리오 B: 사람이 매긴 축별 점수(0~2)
    rubric_scores: Mapped[dict[str, int] | None] = mapped_column(JSONB(none_as_null=True))
    created_at: Mapped[datetime] = _now()


class EvalDatasetReview(Base):
    """정답지 검수 기록(추가 전용). 문항 내용이 바뀌면 해시가 달라져 다시 검수해야 한다."""

    __tablename__ = "eval_dataset_reviews"
    __table_args__ = (
        CheckConstraint("correct OR note <> ''", name="ck_eval_review_note"),
        Index("ix_eval_reviews_item", "item_sha256", "id"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    dataset_name: Mapped[str] = mapped_column(Text)
    item_id: Mapped[str] = mapped_column(Text)
    item_sha256: Mapped[str] = mapped_column(CHAR(64))
    correct: Mapped[bool] = mapped_column(Boolean)
    note: Mapped[str] = mapped_column(Text)
    reviewer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = _now()


class DraftRun(Base):
    """서면 초안. 사실관계는 검수를 마친 마스킹본만 저장한다."""

    __tablename__ = "draft_runs"
    __table_args__ = (
        CheckConstraint("doc_type IN ('notice','review_opinion')", name="ck_draft_doc_type"),
        CheckConstraint(
            "status IN ('FACT_STRUCTURING','RETRIEVAL','ISSUE_CHECKLIST','DRAFT_GENERATION',"
            "'INDEPENDENT_VERIFICATION','PENDING_REVIEWER_APPROVAL','APPROVED','REJECTED',"
            "'USER_EDITING','PAUSED_BUDGET','FAILED')",
            name="ck_draft_status",
        ),
        CheckConstraint(
            "(status IN ('PAUSED_BUDGET','FAILED')) = (resume_step IS NOT NULL) AND "
            "(resume_step IS NULL OR resume_step IN ('FACT_STRUCTURING','RETRIEVAL',"
            "'ISSUE_CHECKLIST','DRAFT_GENERATION','INDEPENDENT_VERIFICATION'))",
            name="ck_draft_resume",
        ),
        CheckConstraint("reviewer_id <> author_id", name="ck_draft_self_review"),
        CheckConstraint(
            "(status = 'APPROVED') = (approved_at IS NOT NULL) AND (status <> 'APPROVED' OR "
            "(reviewer_id IS NOT NULL AND final_draft_json IS NOT NULL "
            "AND verified_content_sha256 IS NOT NULL))",
            name="ck_draft_approved",
        ),
        Index("ix_draft_runs_author", "author_id"),
        Index("ix_draft_runs_reviewer", "reviewer_id"),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    author_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    doc_type: Mapped[str] = mapped_column(Text)
    attached_doc_ids: Mapped[list[str]] = mapped_column(JSONB)
    facts_masked: Mapped[str] = mapped_column(Text)
    entity_binding_json: Mapped[dict[str, dict[str, str]]] = mapped_column(JSONB)
    # NULL: 설정 버전이 생기기 전의 초안
    config_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("prompt_search_configs.id"))
    status: Mapped[str] = mapped_column(Text)
    resume_step: Mapped[str | None] = mapped_column(Text)
    verified_content_sha256: Mapped[str | None] = mapped_column(CHAR(64))
    reviewer_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    reviewer_feedback_masked: Mapped[str | None] = mapped_column(Text)
    final_draft_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = _now()


class DraftStep(Base):
    """단계별 입력·결과 기록(추가 전용)."""

    __tablename__ = "draft_steps"
    __table_args__ = (
        Index("uq_draft_steps", "draft_run_id", "step_name", "attempt_no", unique=True),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    draft_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("draft_runs.id"))
    step_name: Mapped[str] = mapped_column(Text)
    attempt_no: Mapped[int] = mapped_column(Integer)
    input_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)
    output_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)
    citation_report: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    created_at: Mapped[datetime] = _now()


_TASK_TYPES = "task_type IN ('qa','draft_notice','draft_opinion')"


class WorkTask(Base):
    """시간을 재는 과업. 초안은 draft_runs 와 id 가 같고, 완료는 승인이다."""

    __tablename__ = "work_tasks"
    __table_args__ = (
        CheckConstraint(_TASK_TYPES, name="ck_work_task_type"),
        CheckConstraint(
            "(completed_at IS NULL) = (quality_passed IS NULL) AND completed_at >= started_at",
            name="ck_work_task_completed",
        ),
        Index("ix_work_tasks_started", "started_at"),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    task_type: Mapped[str] = mapped_column(Text)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    quality_passed: Mapped[bool | None] = mapped_column(Boolean)


class WorkTimeLog(Base):
    """과업에 사람마다 실제로 쓴 시간. 초안은 작성자와 검토자가 따로 쌓인다."""

    __tablename__ = "work_time_logs"
    __table_args__ = (CheckConstraint("active_seconds >= 0", name="ck_work_time_active"),)
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("work_tasks.id"), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), primary_key=True)
    active_seconds: Mapped[int] = mapped_column(Integer)


class RoiBaseline(Base):
    """손으로 한 과업 한 건의 시간. 고치지 않고, 잘못 적은 것은 voided_at 으로 뺀다."""

    __tablename__ = "roi_baselines"
    __table_args__ = (
        CheckConstraint(_TASK_TYPES, name="ck_baseline_task_type"),
        CheckConstraint("seconds > 0", name="ck_baseline_seconds"),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    task_type: Mapped[str] = mapped_column(Text)
    seconds: Mapped[int] = mapped_column(Integer)
    note: Mapped[str] = mapped_column(Text)
    created_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = _now()
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
