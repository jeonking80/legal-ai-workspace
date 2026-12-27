"""작업 시간과 성과 API. 시간 기록은 자기 작업만, 성과는 검토자와 관리자가 본다."""

from __future__ import annotations

import uuid
from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from app.api.deps import ServicesDep, WorkerDep, require_role
from app.api.notes import NoteBody, checked_note
from app.core.auth import CurrentUser
from app.roi.work import TaskType

router = APIRouter(prefix="/api/roi")
ManagerDep = Annotated[CurrentUser, Depends(require_role("reviewer", "admin"))]


@router.post("/work", status_code=201)
async def start(user: WorkerDep, svc: ServicesDep) -> dict[str, uuid.UUID]:
    """질의응답 과업을 시작한다. 초안은 접수할 때 저절로 시작한다."""
    return {"task_id": await svc.work.start_qa(user)}


class TimeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    seconds: int = Field(ge=1, le=86_400)


@router.post("/work/{task_id}/time", status_code=204)
async def add_time(task_id: uuid.UUID, body: TimeBody, user: WorkerDep, svc: ServicesDep) -> None:
    await svc.work.add_time(user, task_id, body.seconds)


class FinishBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answered: bool


@router.post("/work/{task_id}/finish", status_code=204)
async def finish(task_id: uuid.UUID, body: FinishBody, user: WorkerDep, svc: ServicesDep) -> None:
    await svc.work.finish_qa(user, task_id, body.answered)


@router.get("/summary")
async def summary(
    _: ManagerDep, svc: ServicesDep, start: date | None = None, end: date | None = None
) -> dict[str, Any]:
    return await svc.roi.summary(start, end)


@router.get("/baselines")
async def baselines(_: ManagerDep, svc: ServicesDep) -> list[dict[str, Any]]:
    return await svc.roi.baselines()


class BaselineBody(NoteBody):
    task_type: TaskType
    seconds: int = Field(ge=1, le=7 * 86_400)
    note: str = Field(min_length=1, max_length=1_000)


@router.post("/baselines", status_code=201)
async def add_baseline(
    body: BaselineBody, user: ManagerDep, svc: ServicesDep
) -> dict[str, uuid.UUID]:
    note = await checked_note(svc, body)
    return {"id": await svc.roi.add_baseline(user, body.task_type, body.seconds, note)}


@router.post("/baselines/{baseline_id}/void", status_code=204)
async def void_baseline(baseline_id: uuid.UUID, user: ManagerDep, svc: ServicesDep) -> None:
    await svc.roi.void_baseline(user, baseline_id)
