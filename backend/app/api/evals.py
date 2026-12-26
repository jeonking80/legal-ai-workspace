"""평가 화면 API. 조회는 모두, 판정과 검수는 검토자만."""

from __future__ import annotations

import asyncio
import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict, Field

from app.api.deps import ReviewerDep, Services, ServicesDep, UserDep
from app.qa.service import prepare_text

router = APIRouter(prefix="/api/evals")
Repeat = Annotated[int, Query(ge=1)]


class _NoteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str = Field(default="", max_length=1_000)
    # 이름처럼 보이지만 개인정보가 아니라고 사람이 확인함. 번호 형식은 확인해도 막는다.
    pii_confirmed: bool = False


async def _checked_note(svc: Services, body: _NoteBody) -> str:
    if not body.note.strip():
        return ""
    pii = await asyncio.to_thread(svc.pii)
    return await prepare_text(pii, body.note, [] if body.pii_confirmed else None, "메모")


@router.get("/runs")
async def runs(_: UserDep, svc: ServicesDep) -> list[dict[str, Any]]:
    return await svc.evals.runs()


@router.get("/runs/compare")
async def compare(
    _: UserDep, svc: ServicesDep, base: uuid.UUID, target: uuid.UUID
) -> dict[str, Any]:
    return await svc.evals.compare(base, target)


@router.get("/runs/{run_id}")
async def run(run_id: uuid.UUID, _: UserDep, svc: ServicesDep) -> dict[str, Any]:
    return await svc.evals.run(run_id)


@router.get("/runs/{run_id}/items/{item_id}")
async def run_item(
    run_id: uuid.UUID, item_id: str, _: UserDep, svc: ServicesDep, repeat: Repeat = 1
) -> dict[str, Any]:
    return await svc.evals.item(run_id, item_id, repeat)


class JudgeBody(_NoteBody):
    repeat: int = Field(default=1, ge=1)
    verdict: Literal["pass", "fail"] | None = None
    scores: dict[str, int] | None = None
    tags: list[str] | None = Field(default=None, max_length=10)


@router.post("/runs/{run_id}/items/{item_id}/judgment", status_code=204)
async def judge(
    run_id: uuid.UUID, item_id: str, body: JudgeBody, user: ReviewerDep, svc: ServicesDep
) -> None:
    await svc.evals.judge(
        user,
        run_id,
        item_id,
        body.repeat,
        verdict=body.verdict,
        scores=body.scores,
        tags=body.tags,
        reason=await _checked_note(svc, body),
    )


@router.get("/datasets")
async def datasets(_: UserDep, svc: ServicesDep) -> list[dict[str, Any]]:
    return await svc.evals.datasets()


@router.get("/datasets/{name}")
async def dataset(name: str, _: UserDep, svc: ServicesDep) -> dict[str, Any]:
    return await svc.evals.dataset(name)


class ReviewBody(_NoteBody):
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    correct: bool


@router.post("/datasets/{name}/items/{item_id}/review", status_code=204)
async def review_item(
    name: str, item_id: str, body: ReviewBody, user: ReviewerDep, svc: ServicesDep
) -> None:
    note = await _checked_note(svc, body)
    await svc.evals.review_item(user, name, item_id, body.sha256, body.correct, note)
