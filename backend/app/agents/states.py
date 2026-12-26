"""서면 초안의 상태와 허용된 이동. 모든 상태 변경은 `check_move` 를 거친다.

INPUT_FACTS·PII_REVIEW_AND_BINDING 은 원문을 다루는 단계라 DB 에 남기지 않고 메모리에만 둔다.
"""

from __future__ import annotations

from enum import StrEnum

from app.core.errors import AppError


class DraftStatus(StrEnum):
    FACT_STRUCTURING = "FACT_STRUCTURING"
    RETRIEVAL = "RETRIEVAL"
    ISSUE_CHECKLIST = "ISSUE_CHECKLIST"
    DRAFT_GENERATION = "DRAFT_GENERATION"
    INDEPENDENT_VERIFICATION = "INDEPENDENT_VERIFICATION"
    PENDING_REVIEWER_APPROVAL = "PENDING_REVIEWER_APPROVAL"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    USER_EDITING = "USER_EDITING"
    PAUSED_BUDGET = "PAUSED_BUDGET"
    FAILED = "FAILED"


class InvalidDraftStateError(AppError):
    code = "INVALID_STATE"
    http_status = 409


_S = DraftStatus
# 자동으로 실행되는 단계. 이 순서대로만 나아간다.
RUN_STEPS = (
    _S.FACT_STRUCTURING,
    _S.RETRIEVAL,
    _S.ISSUE_CHECKLIST,
    _S.DRAFT_GENERATION,
    _S.INDEPENDENT_VERIFICATION,
)
STOPPED = frozenset({_S.PAUSED_BUDGET, _S.FAILED})
_MOVES: dict[DraftStatus, frozenset[DraftStatus]] = {
    **{
        step: frozenset({following, *STOPPED})
        for step, following in zip(
            RUN_STEPS, (*RUN_STEPS[1:], _S.PENDING_REVIEWER_APPROVAL), strict=True
        )
    },
    _S.PENDING_REVIEWER_APPROVAL: frozenset({_S.APPROVED, _S.REJECTED, _S.USER_EDITING}),
    _S.REJECTED: frozenset({_S.USER_EDITING, _S.DRAFT_GENERATION}),
    _S.USER_EDITING: frozenset({_S.INDEPENDENT_VERIFICATION}),
    _S.APPROVED: frozenset(),
}


def check_move(current: str, target: DraftStatus, resume_step: str | None = None) -> None:
    """멈춘 초안은 멈춘 바로 그 단계로만 돌아간다(건너뛰기·처음부터 재호출 방지)."""
    status = DraftStatus(current)
    if status in STOPPED:
        allowed = target in RUN_STEPS and target == resume_step
    else:
        allowed = target in _MOVES[status]
    if not allowed:
        raise InvalidDraftStateError(f"지금 상태({status})에서는 할 수 없는 작업입니다")
