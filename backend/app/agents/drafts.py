"""서면 초안의 접수·당사자 매칭·검토자 배정·승인/반려."""

from __future__ import annotations

import contextlib
import hashlib
import json
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import and_, func, insert, or_, select, update
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.agents.content import DraftContent
from app.agents.entity_binding import FACTS, FACTS_LABEL, BindingSource, bind, check_reserved
from app.agents.states import DraftStatus, InvalidDraftStateError, check_move
from app.aiconfig.config import active_config
from app.core.audit import write_audit
from app.core.auth import CurrentUser, ForbiddenError, lock_role
from app.core.errors import AppError
from app.db.models import Document, DraftRun, DraftStep, User, WorkTask
from app.ingestion.documents import check_selectable, reject_unmasked, token_hints
from app.pii.engine import PiiSpan, mask
from app.pii.review_store import EphemeralReviewStore, ReviewSession, ReviewSessionNotFoundError

DraftType = Literal["notice", "review_opinion"]
_PURPOSE = "draft"
PSEUDONYM_NOTICE = (
    "본 초안에는 가명([케이스:임대인1], [문서1:주소1] 등)이 유지되며, 실제 제출용 실명 기입은 "
    "시스템 외부 수작업으로 진행해야 합니다."
)


class DraftNotFoundError(AppError):
    code = "DRAFT_NOT_FOUND"
    http_status = 404


class SelfApprovalError(AppError):
    code = "SELF_APPROVAL_FORBIDDEN"
    http_status = 403


class ReviewerNotAssignedError(AppError):
    code = "REVIEWER_NOT_ASSIGNED"
    http_status = 409


class NotAssignedReviewerError(AppError):
    code = "NOT_ASSIGNED_REVIEWER"
    http_status = 403


class InvalidReviewerError(AppError):
    code = "INVALID_REVIEWER"
    http_status = 422


class VersionConflictError(AppError):
    code = "VERSION_CONFLICT"
    http_status = 409


def content_sha256(draft: Mapping[str, Any]) -> str:
    """키 순서·공백과 무관한 초안 해시(JSONB 는 키 순서를 보존하지 않는다)."""
    canonical = json.dumps(draft, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass(frozen=True)
class _Intake:
    doc_type: DraftType
    document_ids: tuple[uuid.UUID, ...]
    started_at: datetime


class DraftService:
    def __init__(self, engine: AsyncEngine, store: EphemeralReviewStore) -> None:
        self._engine = engine
        self._store = store

    # ── 접수 ─────────────────────────────────────────────────────────────────

    async def create(
        self,
        user: CurrentUser,
        doc_type: DraftType,
        facts: str,
        document_ids: Sequence[uuid.UUID],
        detect: Callable[[str], Awaitable[list[PiiSpan]]],
        previous_id: uuid.UUID | None = None,
    ) -> ReviewSession:
        """원문은 메모리에만 둔다. 검수를 확정해야 같은 id 의 초안이 DB 에 생긴다.

        previous_id: 사실관계를 고쳐 다시 접수하면 처음 접수한 때부터 시간을 잰다.
        """
        async with self._engine.connect() as conn:
            started_at = (await conn.execute(select(func.now()))).scalar_one()
            private = await check_selectable(conn, user, document_ids)
        if previous_id:
            with contextlib.suppress(ReviewSessionNotFoundError):
                started_at = self._store.get(previous_id, user.id, _PURPOSE).context.started_at
        spans = await detect(facts)
        return self._store.create(
            user.id,
            text=facts,
            title="",
            text_spans=spans,
            title_spans=[],
            purpose=_PURPOSE,
            context=_Intake(doc_type, tuple(private), started_at),
        )

    async def preview(
        self, user: CurrentUser, draft_id: uuid.UUID, spans: Sequence[PiiSpan]
    ) -> dict[str, Any]:
        """가린 결과와 매칭할 가명 목록. 아무것도 저장하지 않는다."""
        session = self._store.get(draft_id, user.id, _PURPOSE)
        facts = mask(session.original_text, spans).text
        async with self._engine.connect() as conn:
            sources = await _sources(conn, facts, session.context.document_ids)
        check_reserved(sources)
        return {
            "facts_masked": facts,
            "facts_sha256": _sha256(facts),
            "sources": [
                {"key": s.key, "label": s.label, "tokens": token_hints(s.text)} for s in sources
            ],
        }

    async def confirm(
        self,
        user: CurrentUser,
        draft_id: uuid.UUID,
        spans: Sequence[PiiSpan],
        facts_sha256: str,
        aliases: Mapping[str, Mapping[str, str]],
    ) -> None:
        async def commit(session: ReviewSession) -> None:
            intake: _Intake = session.context
            masked = mask(session.original_text, spans)
            # 가릴 곳이 바뀌면 [인물A] 가 가리키는 사람도 바뀐다. 매칭할 때 본 글과 같아야 한다.
            if _sha256(masked.text) != facts_sha256:
                raise VersionConflictError("가린 내용이 바뀌었습니다. 당사자 매칭을 다시 해 주세요")
            reject_unmasked(masked.text)
            async with self._engine.begin() as conn:
                sources = await _sources(conn, masked.text, intake.document_ids)
                binding = bind(sources, aliases)
                await conn.execute(
                    insert(DraftRun).values(
                        id=draft_id,
                        author_id=user.id,
                        doc_type=intake.doc_type,
                        attached_doc_ids=[str(d) for d in intake.document_ids],
                        facts_masked=masked.text,
                        entity_binding_json=binding,
                        config_id=(await active_config(conn)).id,
                        status=DraftStatus.FACT_STRUCTURING,
                    )
                )
                # 시간을 재는 과업. 품질 기준은 검토자의 승인이다.
                await conn.execute(
                    insert(WorkTask).values(
                        id=draft_id,
                        task_type="draft_notice"
                        if intake.doc_type == "notice"
                        else "draft_opinion",
                        user_id=user.id,
                        started_at=intake.started_at,
                    )
                )
                await write_draft_audit(
                    conn, user, draft_id, "DRAFT_CREATED", documents=len(intake.document_ids)
                )
                await write_draft_audit(
                    conn,
                    user,
                    draft_id,
                    "PII_REVIEW_COMPLETED_ORIGINAL_PURGED",
                    masked=masked.counts,
                )

        await self._store.finalize(draft_id, user.id, commit, _PURPOSE)

    # ── 조회 ─────────────────────────────────────────────────────────────────

    async def list_visible(self, user: CurrentUser) -> list[dict[str, Any]]:
        query = select(
            DraftRun.id,
            DraftRun.doc_type,
            DraftRun.final_draft_json["title"].astext.label("title"),
            DraftRun.status,
            DraftRun.author_id,
            DraftRun.reviewer_id,
            DraftRun.created_at,
            DraftRun.updated_at,
        )
        if user.role != "admin":
            visible = [DraftRun.author_id == user.id]
            if user.role == "reviewer":
                visible += [
                    DraftRun.reviewer_id == user.id,
                    and_(
                        DraftRun.reviewer_id.is_(None),
                        DraftRun.status == DraftStatus.PENDING_REVIEWER_APPROVAL,
                    ),
                ]
            query = query.where(or_(*visible))
        async with self._engine.connect() as conn:
            rows = await conn.execute(query.order_by(DraftRun.updated_at.desc()))
            return [dict(r) for r in rows.mappings()]

    async def get(self, user: CurrentUser, draft_id: uuid.UUID) -> dict[str, Any]:
        async with self._engine.begin() as conn:
            row = await load_draft(conn, draft_id)
            if user.role == "admin":
                await write_draft_audit(conn, user, draft_id, "ADMIN_UPLOADED_DOC_VIEWED")
            elif not can_view(user, row):
                raise ForbiddenError("이 초안을 볼 권한이 없습니다")
            steps = await conn.execute(
                select(
                    DraftStep.step_name,
                    DraftStep.attempt_no,
                    DraftStep.citation_report,
                    DraftStep.output_snapshot["error"].astext.label("error"),
                    DraftStep.output_snapshot["report"].label("budget_report"),
                    DraftStep.created_at,
                )
                .where(DraftStep.draft_run_id == draft_id)
                .order_by(DraftStep.created_at, DraftStep.attempt_no, DraftStep.id)
            )
            return {
                **row._mapping,
                "steps": [dict(s) for s in steps.mappings()],
                "pseudonym_notice": PSEUDONYM_NOTICE,
            }

    async def reviewers(self, user: CurrentUser) -> list[dict[str, Any]]:
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                select(User.id, User.name)
                .where(User.role == "reviewer", User.is_active, User.id != user.id)
                .order_by(User.name)
            )
            return [dict(r) for r in rows.mappings()]

    # ── 검토 ─────────────────────────────────────────────────────────────────

    async def assign_reviewer(
        self, user: CurrentUser, draft_id: uuid.UUID, reviewer_id: uuid.UUID
    ) -> None:
        async with self._engine.begin() as conn:
            # 역할 변경도 역할 → 초안 순서로 잠근다. 거꾸로 하면 서로를 기다리다 멈춘다.
            await lock_role(conn, reviewer_id, shared=True)
            row = await load_draft(conn, draft_id, lock=True)
            # 검토자는 배정을 기다리는 초안을 스스로 맡는 것만 된다. 남의 초안에 멋대로 배정하면
            # 첨부 문서 열람 권한까지 생기기 때문이다.
            claims = _in_pool(row) and user.role == "reviewer" and reviewer_id == user.id
            if row.author_id != user.id and not claims:
                raise ForbiddenError("이 초안의 검토자를 정할 권한이 없습니다")
            if reviewer_id == row.author_id:
                raise SelfApprovalError("작성자는 자기 초안의 검토자가 될 수 없습니다")
            if row.status == DraftStatus.APPROVED:
                raise InvalidDraftStateError("승인이 끝난 초안입니다")
            if await current_reviewer(conn, reviewer_id) is None:
                raise InvalidReviewerError("검토자로 지정할 수 없는 사용자입니다")
            await update_draft(conn, draft_id, reviewer_id=reviewer_id)
            await write_draft_audit(
                conn, user, draft_id, "DRAFT_REVIEWER_ASSIGNED", reviewer_id=str(reviewer_id)
            )

    async def approve(self, user: CurrentUser, draft_id: uuid.UUID, expected_sha256: str) -> None:
        async with self._engine.begin() as conn:
            row = await self._for_decision(conn, user, draft_id, DraftStatus.APPROVED)
            # 화면에서 본 것 = 재검증한 것 = 지금 저장된 것
            stored = content_sha256(row.final_draft_json) if row.final_draft_json else None
            if not expected_sha256 == row.verified_content_sha256 == stored:
                raise VersionConflictError("검증한 뒤 내용이 바뀌었습니다. 다시 확인해 주세요")
            await update_draft(conn, draft_id, status=DraftStatus.APPROVED, approved_at=func.now())
            await conn.execute(
                update(WorkTask)
                .where(WorkTask.id == draft_id)
                .values(completed_at=func.now(), quality_passed=True)
            )
            # 근거가 남김없이 확인되지 않은 채 승인했다면 그 사실을 남긴다.
            content = DraftContent.model_validate(row.final_draft_json)
            open_states = ("contradicted", "insufficient", "needs_source")
            counts = Counter[str](p.status for s in content.sections for p in s.paragraphs)
            await write_draft_audit(
                conn,
                user,
                draft_id,
                "DRAFT_APPROVED",
                content_sha256=expected_sha256,
                unresolved={s: counts[s] for s in open_states if counts[s]},
            )

    async def check_rejectable(self, user: CurrentUser, draft_id: uuid.UUID) -> None:
        """의견을 검사하기 전에 권한·상태 오류부터 알린다. 저장할 때 잠그고 다시 확인한다."""
        async with self._engine.connect() as conn:
            await self._for_decision(conn, user, draft_id, DraftStatus.REJECTED, lock=False)

    async def reject(self, user: CurrentUser, draft_id: uuid.UUID, feedback_masked: str) -> None:
        async with self._engine.begin() as conn:
            await self._for_decision(conn, user, draft_id, DraftStatus.REJECTED)
            await update_draft(
                conn,
                draft_id,
                status=DraftStatus.REJECTED,
                reviewer_feedback_masked=feedback_masked,
            )
            await write_draft_audit(conn, user, draft_id, "DRAFT_REJECTED")

    @staticmethod
    async def _for_decision(
        conn: AsyncConnection,
        user: CurrentUser,
        draft_id: uuid.UUID,
        target: DraftStatus,
        *,
        lock: bool = True,
    ) -> Row[Any]:
        if user.role != "reviewer":
            raise ForbiddenError("검토자만 할 수 있습니다")
        row = await load_draft(conn, draft_id, lock=lock)
        if row.author_id == user.id:
            raise SelfApprovalError("자기가 쓴 초안은 승인하거나 반려할 수 없습니다")
        if row.reviewer_id is None:
            raise ReviewerNotAssignedError("검토자가 배정되지 않았습니다")
        if row.reviewer_id != user.id:
            raise NotAssignedReviewerError("이 초안에 배정된 검토자가 아닙니다")
        check_move(row.status, target)
        return row


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _in_pool(row: Row[Any]) -> bool:
    return row.reviewer_id is None and row.status == DraftStatus.PENDING_REVIEWER_APPROVAL


def can_view(user: CurrentUser, row: Row[Any]) -> bool:
    if row.author_id == user.id:
        return True
    return user.role == "reviewer" and (row.reviewer_id == user.id or _in_pool(row))


async def load_draft(conn: AsyncConnection, draft_id: uuid.UUID, *, lock: bool = False) -> Row[Any]:
    query = select(DraftRun.__table__).where(DraftRun.id == draft_id)
    row = (await conn.execute(query.with_for_update() if lock else query)).first()
    if row is None:
        raise DraftNotFoundError("초안을 찾을 수 없습니다")
    return row


async def current_reviewer(conn: AsyncConnection, user_id: uuid.UUID | None) -> uuid.UUID | None:
    """지금도 검토를 맡을 수 있는 사람이면 그대로, 아니면 None"""
    return await conn.scalar(
        select(User.id).where(User.id == user_id, User.role == "reviewer", User.is_active)
    )


async def update_draft(conn: AsyncConnection, draft_id: uuid.UUID, **values: Any) -> None:
    await conn.execute(
        update(DraftRun)
        .where(DraftRun.id == draft_id)
        .values(**values, updated_at=datetime.now(UTC))
    )


async def write_draft_audit(
    conn: AsyncConnection, user: CurrentUser, draft_id: uuid.UUID, event: str, **detail: Any
) -> None:
    await write_audit(
        conn,
        event,
        actor_role=user.role,
        actor_id=user.id,
        target_type="draft",
        target_id=str(draft_id),
        detail=detail,
    )


async def _sources(
    conn: AsyncConnection, facts: str, document_ids: Sequence[uuid.UUID]
) -> list[BindingSource]:
    rows = await conn.execute(
        select(Document.id, Document.masked_text).where(Document.id.in_(document_ids))
    )
    texts = {r.id: r.masked_text for r in rows}
    return [
        BindingSource(FACTS, FACTS_LABEL, facts),
        *(BindingSource(str(d), f"문서{n}", texts[d]) for n, d in enumerate(document_ids, 1)),
    ]
