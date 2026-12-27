"""평가 화면 API. 조회는 모두, 실행·판정·검수·설정은 검토자만."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict, Field

from app.aiconfig.config import Rules
from app.api.deps import ReviewerDep, ServicesDep, UserDep
from app.api.notes import NoteBody, checked, checked_note
from app.eval.configs import SearchEdit

router = APIRouter(prefix="/api/evals")
Repeat = Annotated[int, Query(ge=1)]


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


class JudgeBody(NoteBody):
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
        reason=await checked_note(svc, body),
    )


@router.get("/datasets")
async def datasets(_: UserDep, svc: ServicesDep) -> list[dict[str, Any]]:
    return await svc.evals.datasets()


@router.get("/datasets/{name}")
async def dataset(name: str, _: UserDep, svc: ServicesDep) -> dict[str, Any]:
    return await svc.evals.dataset(name)


class ReviewBody(NoteBody):
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    correct: bool


@router.post("/datasets/{name}/items/{item_id}/review", status_code=204)
async def review_item(
    name: str, item_id: str, body: ReviewBody, user: ReviewerDep, svc: ServicesDep
) -> None:
    note = await checked_note(svc, body)
    await svc.evals.review_item(user, name, item_id, body.sha256, body.correct, note)


# ── 평가 실행 ────────────────────────────────────────────────────────────────


class TargetBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dataset: str
    config_id: uuid.UUID


class ConfirmBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # 화면에서 확인한 최대 비용. 서버가 다시 셈한 값과 다르면 시작하지 않는다.
    confirmed_cost_usd: Decimal = Field(ge=0)


class StartBody(TargetBody, ConfirmBody):
    pass


@router.post("/estimate")
async def estimate(body: TargetBody, _: ReviewerDep, svc: ServicesDep) -> dict[str, Any]:
    return await svc.launcher.estimate(body.dataset, body.config_id)


@router.post("/runs", status_code=202)
async def start_run(body: StartBody, user: ReviewerDep, svc: ServicesDep) -> dict[str, uuid.UUID]:
    run_id = await svc.launcher.start(user, body.dataset, body.config_id, body.confirmed_cost_usd)
    return {"run_id": run_id}


@router.post("/runs/{run_id}/estimate")
async def estimate_resume(run_id: uuid.UUID, _: ReviewerDep, svc: ServicesDep) -> dict[str, Any]:
    return await svc.launcher.estimate_resume(run_id)


@router.post("/runs/{run_id}/resume", status_code=202)
async def resume_run(
    run_id: uuid.UUID, body: ConfirmBody, user: ReviewerDep, svc: ServicesDep
) -> dict[str, uuid.UUID]:
    await svc.launcher.resume(user, run_id, body.confirmed_cost_usd)
    return {"run_id": run_id}


@router.post("/runs/{run_id}/stop", status_code=204)
async def stop_run(run_id: uuid.UUID, _: ReviewerDep, svc: ServicesDep) -> None:
    await svc.launcher.stop(run_id)


# ── 설정 버전 ────────────────────────────────────────────────────────────────


@router.get("/configs")
async def configs(_: UserDep, svc: ServicesDep) -> dict[str, Any]:
    return {**await svc.configs.overview(), "can_run": svc.launcher.live}


class ConfigBody(NoteBody):
    base_id: uuid.UUID
    prompts: Rules
    search: SearchEdit
    note: str = Field(min_length=1, max_length=200)


@router.post("/configs", status_code=201)
async def save_config(
    body: ConfigBody, user: ReviewerDep, svc: ServicesDep
) -> dict[str, uuid.UUID]:
    async def check(text: str) -> str:
        return await checked(svc, text, body.pii_confirmed, "규칙")

    note = await checked_note(svc, body)
    config_id = await svc.configs.save(user, body.base_id, body.prompts, body.search, note, check)
    return {"id": config_id}


@router.post("/configs/{config_id}/activate", status_code=204)
async def activate_config(config_id: uuid.UUID, user: ReviewerDep, svc: ServicesDep) -> None:
    await svc.configs.activate(user, config_id)
