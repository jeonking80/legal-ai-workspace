"""관리 화면 API. 모두 관리자만 쓴다."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from app.api.deps import AdminDep, ServicesDep, require_role
from app.api.notes import NoteBody, checked_note
from app.core.errors import AppError
from app.ingestion.documents import reject_unmasked
from app.ingestion.parsers import normalize

router = APIRouter(prefix="/api/admin", dependencies=[Depends(require_role("admin"))])

Scope = Literal["request", "demo_temp", "qa_single", "draft_agent", "eval_run", "daily", "monthly"]
Tokens = Annotated[int, Field(gt=0, le=1_000_000_000)]
Cost = Annotated[Decimal, Field(gt=0, le=10_000, decimal_places=8)]


class InvalidBudgetChangeError(AppError):
    code = "INVALID_BUDGET_CHANGE"
    http_status = 422


@router.get("/audit-logs")
async def audit_logs(
    svc: ServicesDep,
    start: date | None = None,
    end: date | None = None,
    event_type: Annotated[str | None, Query(pattern=r"^[A-Z0-9_]{1,100}$")] = None,
    actor_id: uuid.UUID | None = None,
    before: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
) -> dict[str, Any]:
    return await svc.admin.audit_logs(
        start=start, end=end, event_type=event_type, actor_id=actor_id, before=before
    )


@router.get("/documents")
async def documents(svc: ServicesDep) -> list[dict[str, Any]]:
    return await svc.admin.documents()


# ── 사용자 ───────────────────────────────────────────────────────────────────


@router.get("/users")
async def users(svc: ServicesDep) -> list[dict[str, Any]]:
    return await svc.admin.users()


class RoleBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["practitioner", "reviewer", "admin"]


@router.put("/users/{user_id}/role", status_code=204)
async def change_role(user_id: uuid.UUID, body: RoleBody, user: AdminDep, svc: ServicesDep) -> None:
    await svc.admin.change_role(user, user_id, body.role)


# ── 예산 ─────────────────────────────────────────────────────────────────────


class _ReasonBody(NoteBody):
    note: str = Field(min_length=1, max_length=1_000)


class LimitBody(_ReasonBody):
    """적은 값이 그대로 새 상한이 된다. 비우면 그 상한은 없앤다(둘 다 비울 수는 없다)."""

    scope: Scope
    max_tokens: Tokens | None
    max_cost_usd: Cost | None
    calibrated: bool


@router.put("/budget/policies", status_code=204)
async def set_limit(body: LimitBody, user: AdminDep, svc: ServicesDep) -> None:
    reason = await checked_note(svc, body)
    with _refusals():
        await svc.admin_breaker.set_limit(
            body.scope,
            reason=reason,
            max_tokens=body.max_tokens,
            max_cost_usd=body.max_cost_usd,
            clear_tokens=body.max_tokens is None,
            clear_cost=body.max_cost_usd is None,
            calibrated=body.calibrated,
            actor=user,
        )


class UnlockBody(_ReasonBody):
    scope: Literal["daily", "monthly", "demo_temp"]
    new_limit_tokens: Tokens | None = None
    new_limit_cost_usd: Cost | None = None
    one_time_override_tokens: Tokens | None = None


@router.post("/budget/unlock", status_code=204)
async def unlock(body: UnlockBody, user: AdminDep, svc: ServicesDep) -> None:
    reason = await checked_note(svc, body)
    with _refusals():
        await svc.admin_breaker.unlock(
            body.scope,
            reason=reason,
            new_limit_tokens=body.new_limit_tokens,
            new_limit_cost_usd=body.new_limit_cost_usd,
            one_time_override_tokens=body.one_time_override_tokens,
            actor=user,
        )


@contextlib.contextmanager
def _refusals() -> Iterator[None]:
    """차단기는 명령줄과 함께 쓰므로 거부 이유를 ValueError 로 알린다."""
    try:
        yield
    except ValueError as err:
        raise InvalidBudgetChangeError(str(err)) from err


# ── 개인정보 규칙 ────────────────────────────────────────────────────────────


@router.get("/pii-rules")
async def pii_rules(svc: ServicesDep) -> dict[str, Any]:
    return await svc.pii_rules.overview()


# 문서와 똑같이 다듬는다. 폭 없는 문자를 끼워 번호 검사를 지나치지 못하게 한다.
RuleText = Annotated[str, Field(max_length=2_000), AfterValidator(normalize)]


class RulesBody(_ReasonBody):
    base_id: uuid.UUID
    # 개수와 길이는 저장할 때 이유와 함께 알린다. 여기서는 지나친 입력만 막는다.
    allow_patterns: list[RuleText] = Field(max_length=1_000)
    not_person: list[RuleText] = Field(max_length=5_000)


@router.post("/pii-rules", status_code=201)
async def save_pii_rules(body: RulesBody, user: AdminDep, svc: ServicesDep) -> dict[str, Any]:
    reject_unmasked(*body.allow_patterns, *body.not_person)
    note = await checked_note(svc, body)
    return await svc.pii_rules.save(user, body.base_id, body.allow_patterns, body.not_person, note)


@router.post("/pii-rules/{version_id}/activate")
async def activate_pii_rules(
    version_id: uuid.UUID, user: AdminDep, svc: ServicesDep
) -> dict[str, Any]:
    return await svc.pii_rules.activate(user, version_id)
