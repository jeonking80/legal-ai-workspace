"""도중에 죽은 평가 실행의 뒷정리."""

from __future__ import annotations

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.models import EvalDataset, EvalRun
from app.eval import drafts, runner
from app.eval.lock import EvalLock
from app.llm.circuit_breaker import BudgetCircuitBreaker


async def recover(engine: AsyncEngine, breaker: BudgetCircuitBreaker, lock: EvalLock) -> int:
    """전역 잠금을 쥐었는데도 `running` 이고 실행별 잠금까지 비어 있으면 죽은 실행이다.

    답을 받지 못한 호출은 비용이 나갔을 수 있으므로 예약한 최대치를 바로 원장에 적는다.
    """
    async with engine.connect() as conn:
        rows = await conn.execute(
            select(EvalRun.id, EvalRun.purpose, EvalRun.item_ids, EvalDataset.scenario)
            .join(EvalDataset, EvalDataset.id == EvalRun.dataset_id)
            .where(EvalRun.status == "running")
        )
        found = rows.all()
    count = 0
    for run in found:
        if not await lock.try_run(run.id):
            continue
        try:
            drafting = run.scenario == "B"
            tasks = drafts.task_ids(run) if drafting else [str(run.id)]
            await breaker.expire_tasks(tasks)
            async with engine.begin() as conn:
                await conn.execute(
                    update(EvalRun)
                    .where(EvalRun.id == run.id)
                    .values(status="interrupted", finished_at=func.now())
                )
                await (drafts if drafting else runner).refresh_metrics(conn, run.id)
            count += 1
        finally:
            await lock.release_run(run.id)
    return count
