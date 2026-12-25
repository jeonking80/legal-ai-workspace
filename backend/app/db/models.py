from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    CHAR,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# 설계서의 NUMERIC(10,4) 는 $0.0001 미만 호출을 0 으로 반올림해 누적 비용이 과소 집계되므로
# 소수 8자리를 쓴다.
USD = Numeric(16, 8)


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
